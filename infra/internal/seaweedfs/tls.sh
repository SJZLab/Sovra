#!/bin/sh
# FTF-R008 -- one-shot: the mutual-TLS material for SeaweedFS's gRPC (Law 18). SeaweedFS's S3 gRPC
# service (Configure, which replaces the S3 identities) listens on the network next to the S3
# gateway and cannot be bound apart from it, so every SeaweedFS gRPC endpoint requires a client
# certificate signed by this CA, with the common name sovra-seaweedfs. Run in the pinned Python base
# image (it has openssl). The CA key exists only in this container's /tmp (a tmpfs) and is deleted
# once the certificate is signed. Existing material is kept (idempotent).
set -eu
T=/tls
if [ -s "$T/node.pem" ]; then
	echo "seaweedfs TLS material already present"
	exit 0
fi
umask 077
cat > /tmp/node.ext <<'EXT'
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=DNS:localhost,IP:127.0.0.1,DNS:seaweedfs-mlflow,DNS:seaweedfs-factory
EXT
openssl req -x509 -newkey rsa:3072 -nodes -keyout /tmp/ca.key -out "$T/ca.pem" -days 825 \
	-subj "/CN=sovra-seaweedfs-ca" \
	-addext "basicConstraints=critical,CA:true" -addext "keyUsage=critical,keyCertSign,cRLSign"
openssl req -newkey rsa:3072 -nodes -keyout "$T/node.key" -out /tmp/node.csr -subj "/CN=sovra-seaweedfs"
openssl x509 -req -in /tmp/node.csr -CA "$T/ca.pem" -CAkey /tmp/ca.key -CAcreateserial \
	-days 825 -extfile /tmp/node.ext -out "$T/node.pem"
chmod 644 "$T/ca.pem" "$T/node.pem"
chmod 600 "$T/node.key"
rm -f /tmp/ca.key /tmp/ca.srl /tmp/node.csr
echo "seaweedfs TLS material created"
