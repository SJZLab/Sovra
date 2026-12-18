#!/bin/sh
# FTF-R008 -- one-shot: the mutual-TLS material for the Temporal frontend (Section 77.3, Temporal:
# "authenticated worker task queues"). Run in the pinned Python base image (it has openssl).
#   /tls/server   the server/frontend certificate and key, and the CA certificate (Temporal only)
#   /tls/factory   the Factory API's client certificate and key (CN sovra-factory), and the CA
#   /tls/workflow  the workflow worker's client certificate and key (CN sovra-workflow), and the CA
#   /tls/admin     the namespace bootstrap's client certificate and key (CN sovra-temporal-admin)
# FTF-0801-P1 (Control-plane ruling, option A): the compact placement authorizes Temporal callers
# by client certificate only (no token layer: that needs OpenBao on the `secrets` network, which
# only OpenBao joins, FTF-0803 D198). So the CA issues exactly these named client certificates,
# one per caller and never shared, and any holder of one is a full client of the namespace.
# The CA's private key exists only in this container's /tmp (a tmpfs) and is deleted once the
# certificates are signed, so no further certificate can be issued from these volumes. Existing
# material is kept (idempotent).
set -eu
S=/tls/server
F=/tls/factory
W=/tls/workflow
A=/tls/admin
if [ -s "$S/server.pem" ] && [ -s "$F/client.pem" ] && [ -s "$W/client.pem" ] && [ -s "$A/client.pem" ]; then
	echo "temporal TLS material already present"
	exit 0
fi
umask 077
cd /tmp
cat > /tmp/server.ext <<'EXT'
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=DNS:temporal,DNS:localhost,IP:127.0.0.1
EXT
cat > /tmp/client.ext <<'EXT'
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=clientAuth
EXT
openssl req -x509 -newkey rsa:3072 -nodes -keyout /tmp/ca.key -out /tmp/ca.pem -days 825 \
	-subj "/CN=sovra-temporal-ca" \
	-addext "basicConstraints=critical,CA:true" -addext "keyUsage=critical,keyCertSign,cRLSign"
openssl req -newkey rsa:3072 -nodes -keyout "$S/server.key" -out /tmp/server.csr -subj "/CN=temporal"
openssl x509 -req -in /tmp/server.csr -CA /tmp/ca.pem -CAkey /tmp/ca.key -CAcreateserial \
	-days 825 -extfile /tmp/server.ext -out "$S/server.pem"
client() {
	openssl req -newkey rsa:3072 -nodes -keyout "$1/client.key" -out /tmp/client.csr -subj "/CN=$2"
	openssl x509 -req -in /tmp/client.csr -CA /tmp/ca.pem -CAkey /tmp/ca.key -CAcreateserial \
		-days 825 -extfile /tmp/client.ext -out "$1/client.pem"
	cp /tmp/ca.pem "$1/ca.pem"
	chmod 644 "$1/ca.pem" "$1/client.pem"
	chmod 600 "$1/client.key"
	chown -R "$3" "$1"
}
cp /tmp/ca.pem "$S/ca.pem"
chmod 644 "$S/ca.pem" "$S/server.pem"
chmod 600 "$S/server.key"
# Temporal's own user owns its server material; each client's material is owned by the user its
# one caller runs as (the Factory image's 10001; the admin tools image's 1000).
chown -R 1000:1000 "$S"
client "$F" sovra-factory 10001:10001
client "$W" sovra-workflow 10001:10001
client "$A" sovra-temporal-admin 1000:1000
# The CA key exists only to sign the certificates above. Delete it (and the requests) now;
# /tmp is also a tmpfs in compose, so nothing of it survives in the exited container.
rm -f /tmp/ca.key /tmp/ca.srl /tmp/server.csr /tmp/client.csr
echo "temporal TLS material created"
