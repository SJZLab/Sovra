#!/bin/sh
# FTF-R008 -- one-shot: the mutual-TLS material for the Temporal frontend (Section 77.3, Temporal:
# "authenticated worker task queues"). Run in the pinned Python base image (it has openssl).
#   /tls/server   the server/frontend certificate and key, and the CA certificate (Temporal only)
#   /tls/factory  one client certificate and key for the Factory, and the CA certificate
# The CA's private key exists only in this container's /tmp (a tmpfs) and is deleted once the two
# certificates are signed, so no further certificate can be issued from these volumes. Existing
# material is kept (idempotent).
set -eu
S=/tls/server
F=/tls/factory
if [ -s "$S/server.pem" ] && [ -s "$F/client.pem" ]; then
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
openssl req -newkey rsa:3072 -nodes -keyout "$F/client.key" -out /tmp/client.csr -subj "/CN=sovra-factory"
openssl x509 -req -in /tmp/client.csr -CA /tmp/ca.pem -CAkey /tmp/ca.key -CAcreateserial \
	-days 825 -extfile /tmp/client.ext -out "$F/client.pem"
cp /tmp/ca.pem "$S/ca.pem"
cp /tmp/ca.pem "$F/ca.pem"
chmod 644 "$S/ca.pem" "$S/server.pem" "$F/ca.pem" "$F/client.pem"
chmod 600 "$S/server.key" "$F/client.key"
# Temporal's own user, and the unprivileged user the Factory processes run as.
chown -R 1000:1000 "$S"
chown -R 65534:65534 "$F"
# The CA key exists only to sign the two certificates above. Delete it (and the requests) now;
# /tmp is also a tmpfs in compose, so nothing of it survives in the exited container.
rm -f /tmp/ca.key /tmp/ca.srl /tmp/server.csr /tmp/client.csr
echo "temporal TLS material created"
