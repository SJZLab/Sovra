#!/bin/sh
# FTF-R008 -- one-shot: the mutual-TLS material for SeaweedFS's gRPC (Law 18). SeaweedFS's S3 gRPC
# service (Configure, which replaces the S3 identities) listens on the network next to the S3
# gateway and cannot be bound apart from it, so every SeaweedFS gRPC endpoint requires a client
# certificate signed by this CA. Each instance gets its own certificate and accepts only its own
# common name (sovra-seaweedfs-<owner>), so one instance's certificate cannot call the other's
# Configure. Run in the pinned Python base image (it has openssl). The CA key exists only in this
# container's /tmp (a tmpfs) and is deleted once the certificates are signed. Existing material is
# kept (idempotent).
set -eu
if [ -s /tls/mlflow/node.pem ] && [ -s /tls/factory/node.pem ]; then
	echo "seaweedfs TLS material already present"
	exit 0
fi
umask 077
openssl req -x509 -newkey rsa:3072 -nodes -keyout /tmp/ca.key -out /tmp/ca.pem -days 825 \
	-subj "/CN=sovra-seaweedfs-ca" \
	-addext "basicConstraints=critical,CA:true" -addext "keyUsage=critical,keyCertSign,cRLSign"
for owner in mlflow factory; do
	T=/tls/$owner
	cat > /tmp/node.ext <<EXT
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=DNS:localhost,IP:127.0.0.1,DNS:seaweedfs-$owner
EXT
	openssl req -newkey rsa:3072 -nodes -keyout "$T/node.key" -out /tmp/node.csr \
		-subj "/CN=sovra-seaweedfs-$owner"
	openssl x509 -req -in /tmp/node.csr -CA /tmp/ca.pem -CAkey /tmp/ca.key -CAcreateserial \
		-days 825 -extfile /tmp/node.ext -out "$T/node.pem"
	cp /tmp/ca.pem "$T/ca.pem"
	chmod 644 "$T/ca.pem" "$T/node.pem"
	chmod 600 "$T/node.key"
done
rm -f /tmp/ca.key /tmp/ca.srl /tmp/node.csr
echo "seaweedfs TLS material created"
