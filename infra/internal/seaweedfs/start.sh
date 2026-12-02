#!/bin/sh
# FTF-R008 -- one SeaweedFS instance per storage owner (usage: start.sh mlflow | factory).
#
# Isolation is by instance, not only by identity: each instance holds exactly one identity, so no
# request can name another owner's bucket as a source (an S3 CopyObject / UploadPartCopy does not
# re-check the source bucket's permission in SeaweedFS, so two owners never share an instance).
#
# Only the S3 gateway listens on the network. The master, volume server and filer -- which accept
# unauthenticated reads and writes of raw objects -- bind to the container's loopback and are
# reachable from no other container. There is no anonymous identity: an unsigned request is refused.
# The S3 gRPC service shares the gateway's bind address, so every gRPC endpoint here requires a
# client certificate from the deployment's SeaweedFS CA with this instance's own common name
# (security.toml below): a client without it -- the other owner's instance included -- cannot
# reach Configure, which would otherwise replace the identities.
set -eu
owner=${1:-}
case "$owner" in
mlflow) buckets="mlflow-artifacts" ;;
factory) buckets="sovra-*" ;;
*)
	echo "usage: start.sh mlflow|factory" >&2
	exit 2
	;;
esac
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
access=$(secret "sovra_s3_${owner}_access_key")
key=$(secret "sovra_s3_${owner}_secret_key")
umask 077
cat > /tmp/s3-identities.json <<JSON
{
  "identities": [
    {
      "name": "${owner}",
      "credentials": [{"accessKey": "${access}", "secretKey": "${key}"}],
      "actions": ["Admin:${buckets}", "Read:${buckets}", "Write:${buckets}", "List:${buckets}", "Tagging:${buckets}"]
    }
  ]
}
JSON
unset access key
cert=/etc/sovra/seaweedfs-tls/node.pem
pkey=/etc/sovra/seaweedfs-tls/node.key
[ -s "$cert" ] && [ -s "$pkey" ] || { echo "seaweedfs TLS material is missing" >&2; exit 1; }
{
	printf '[grpc]\nca = "/etc/sovra/seaweedfs-tls/ca.pem"\n\n'
	for part in master volume filer s3 client; do
		printf '[grpc.%s]\ncert = "%s"\nkey = "%s"\nallowed_commonNames = "sovra-seaweedfs-%s"\n\n' "$part" "$cert" "$pkey" "$owner"
	done
} > /tmp/security.toml
# SeaweedFS reads security.toml from its working directory first.
cd /tmp
exec weed server -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 \
	-s3 -s3.port=8333 -s3.ip.bind=0.0.0.0 -s3.config=/tmp/s3-identities.json \
	-master.volumeSizeLimitMB=64 -volume.max=64
