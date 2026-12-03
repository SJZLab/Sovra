#!/bin/sh
# FTF-R008-P2a -- the object-store stand-in (INTERNAL_PRODUCTION; usage: start.sh factory|mlflow).
#
# The compact placement's isolation (infra/internal/seaweedfs/start.sh): one instance per storage
# owner holding exactly that owner's identity, the master, volume server and filer bound to the
# container's loopback, no anonymous identity. Added here: the S3 gateway serves only TLS (its
# port answers a plaintext request with a refusal), with the stand-in's certificate from the
# placement CA, and every gRPC endpoint requires a client certificate from the same CA whose
# common name is this instance's own service name.
set -eu
owner=${1:-}
case "$owner" in
factory) buckets="sovra-*" ;;
mlflow) buckets="mlflow-artifacts" ;;
*)
	echo "usage: start.sh factory|mlflow" >&2
	exit 2
	;;
esac
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
cert=/etc/sovra/tls/tls.crt
pkey=/etc/sovra/tls/tls.key
ca=/etc/sovra/placement-ca/ca.crt
[ -s "$cert" ] && [ -s "$pkey" ] && [ -s "$ca" ] || { echo "object store TLS material is missing" >&2; exit 1; }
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
{
	printf '[grpc]\nca = "%s"\n\n' "$ca"
	for part in master volume filer s3 client; do
		printf '[grpc.%s]\ncert = "%s"\nkey = "%s"\nallowed_commonNames = "seaweedfs-%s"\n\n' "$part" "$cert" "$pkey" "$owner"
	done
} > /tmp/security.toml
# SeaweedFS reads security.toml from its working directory first.
cd /tmp
exec weed server -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 \
	-s3 -s3.port=8333 -s3.ip.bind=0.0.0.0 -s3.config=/tmp/s3-identities.json \
	-s3.cert.file="$cert" -s3.key.file="$pkey" \
	-master.volumeSizeLimitMB=64 -volume.max=64
