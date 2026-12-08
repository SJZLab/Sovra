#!/bin/sh
# FTF-R008-P2a2b -- OpenSearch for Argilla's search only (Section 79.1), the chart form of
# infra/internal/opensearch/start.sh, with its security plugin ON and no demo configuration:
#   * TLS on the HTTP and transport layers from OpenSearch's own CA (FTF-R008-P2b), which issued
#     only its node certificate (`opensearch`, mounted at config/sovra-tls) and the admin
#     certificate; the node trusts that CA alone (config/sovra-ca), and the CA key is never here;
#     client certificates are optional on HTTP (clientauth_mode OPTIONAL): only the admin DN
#     below gets anything from one, everyone else authenticates with a password;
#   * HTTP basic authentication only, no anonymous access;
#   * two internal users from Secret files: `admin` (all_access, for the operator) and `argilla`
#     (only its own `rg.*` indices and the cluster calls Argilla makes).
#   * the security configuration (users, roles, mappings) is applied by the `security-admin`
#     container of the same pod, with the chart's admin certificate (CN sovra-opensearch-admin,
#     issued by OpenSearch's own CA, the only admin DN), every time the pod starts: a changed Secret rolls the pod, so a rotated
#     password replaces the old one (FTF-R008-P2b). The node never seeds it from files.
# Usage: start.sh config | health | admin | (no argument: start the node).
#   config -- the init container: copy the image's own config directory into the writable volume
#             mounted at /sovra-config (the root filesystem is read-only).
#   health -- the readiness probe, as the argilla user over TLS on the pod's own loopback (the pod
#             maps `opensearch` to 127.0.0.1), the certificate verified for that name.
#   admin  -- the security-admin container: wait for the node, apply the configuration with
#             securityadmin.sh, then stay idle; it is Ready (and so the pod, and so its Service)
#             only after this start's apply succeeded (a failed apply stops the container).
set -eu
C=/usr/share/opensearch/config
CA=$C/sovra-ca/ca.crt
case "${1:-}" in
config)
	cp -R "$C/." /sovra-config/
	# The mountpoints of the certificate volumes: the security-admin container mounts this volume
	# read-only, so they must exist before any container starts, whichever starts first.
	mkdir -p /sovra-config/sovra-tls /sovra-config/sovra-ca
	exit 0
	;;
health)
	# The credential reaches curl on stdin, never on its command line.
	printf 'user = "argilla:%s"\n' "$(cat /run/secrets/sovra_opensearch_argilla)" |
		curl -sf -K - --cacert "$CA" https://opensearch:9200/_cluster/health >/dev/null
	exit $?
	;;
admin | "") ;;
*)
	echo "usage: start.sh [config|health|admin]" >&2
	exit 2
	;;
esac
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
umask 077

if [ "${1:-}" = admin ]; then
	S=/tmp/sovra-security
	# The container is Ready only once this start's apply succeeded (its readiness probe checks
	# the marker): the node's own probe cannot tell an old security index from a re-applied one.
	# The marker and the key copy are removed at every start and, the copy, on every exit.
	rm -f /tmp/sovra-applied
	rm -rf "$S"
	trap 'rm -rf "$S"' EXIT
	mkdir -p "$S"
	# The image's defaults for the types this chart does not set (action groups, tenants, nodes
	# DN, allow list, audit); every user, role and mapping below replaces the image's demo ones.
	cp "$C"/opensearch-security/*.yml "$S/"
	# The password reaches hash.sh in its environment (-env), never on its command line.
	hash() { SOVRA_HASH_INPUT="$1" /usr/share/opensearch/plugins/opensearch-security/tools/hash.sh -env SOVRA_HASH_INPUT 2>/dev/null | tail -n 1; }
	admin_pw=$(secret sovra_opensearch_admin)
	argilla_pw=$(secret sovra_opensearch_argilla)
	admin_hash=$(hash "$admin_pw")
	argilla_hash=$(hash "$argilla_pw")
	unset admin_pw argilla_pw
	[ -n "$admin_hash" ] && [ -n "$argilla_hash" ] || { echo "hash.sh produced no hash" >&2; exit 1; }
	cat > "$S/config.yml" <<-'YML'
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
	cat > "$S/internal_users.yml" <<-YML
	_meta: {type: internalusers, config_version: 2}
	admin:
	  hash: "${admin_hash}"
	  reserved: true
	  backend_roles: [admin]
	argilla:
	  hash: "${argilla_hash}"
	  reserved: true
	YML
	cat > "$S/roles.yml" <<-'YML'
	_meta: {type: roles, config_version: 2}
	sovra_argilla:
	  reserved: true
	  cluster_permissions: [cluster_monitor, cluster_composite_ops, "indices:data/read/scroll*"]
	  index_permissions:
	    - index_patterns: ["rg.*"]
	      allowed_actions: [indices_all]
	YML
	cat > "$S/roles_mapping.yml" <<-'YML'
	_meta: {type: rolesmapping, config_version: 2}
	all_access:
	  reserved: true
	  users: [admin]
	sovra_argilla:
	  reserved: true
	  users: [argilla]
	YML
	unset admin_hash argilla_hash
	# Wait for the node's TLS listener (any HTTP answer: the security index may not exist yet).
	i=0
	until curl -s -o /dev/null --cacert "$CA" https://opensearch:9200/; do
		i=$((i + 1))
		[ "$i" -lt 120 ] || { echo "opensearch did not answer on 9200" >&2; exit 1; }
		sleep 2
	done
	# securityadmin reads PKCS#8 only; the chart's keys are PKCS#1 (RSA). Wrap the key in its
	# PKCS#8 envelope (the rsaEncryption algorithm identifier), in this container's /tmp only.
	SOVRA_KEY_IN=/etc/sovra/opensearch-admin/tls.key SOVRA_KEY_OUT="$S/admin.key" python3 - <<'PY'
import base64, os, sys
def der(tag, body):
    n = len(body)
    size = bytes([n]) if n < 128 else bytes([0x80 | len(n.to_bytes((n.bit_length() + 7) // 8, "big"))]) + n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag]) + size + body
text = open(os.environ["SOVRA_KEY_IN"]).read()
if "BEGIN RSA PRIVATE KEY" not in text:
    sys.exit("the admin key is not an RSA (PKCS#1) key")
pkcs1 = base64.b64decode("".join(l for l in text.splitlines() if l and not l.startswith("-----")))
algorithm = der(0x30, bytes.fromhex("06092a864886f70d0101010500"))
pkcs8 = der(0x30, bytes.fromhex("020100") + algorithm + der(0x04, pkcs1))
b64 = base64.b64encode(pkcs8).decode()
open(os.environ["SOVRA_KEY_OUT"], "w").write("-----BEGIN PRIVATE KEY-----\n" + "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64)) + "\n-----END PRIVATE KEY-----\n")
PY
	/usr/share/opensearch/plugins/opensearch-security/tools/securityadmin.sh -cd "$S" -icl \
		-h opensearch -p 9200 -cacert "$CA" \
		-cert /etc/sovra/opensearch-admin/tls.crt -key "$S/admin.key"
	rm -rf "$S"
	touch /tmp/sovra-applied
	echo "security configuration applied"
	exec sleep infinity
fi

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
plugins.security.ssl.http.clientauth_mode: OPTIONAL
plugins.security.authcz.admin_dn: ["CN=sovra-opensearch-admin"]
plugins.security.nodes_dn: ["CN=opensearch"]
plugins.security.restapi.roles_enabled: ["all_access"]
plugins.security.audit.type: internal_opensearch
YML
exec /usr/share/opensearch/opensearch-docker-entrypoint.sh opensearch
