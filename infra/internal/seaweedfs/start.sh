#!/bin/sh
# FTF-R008 -- one SeaweedFS instance per storage owner (usage: start.sh mlflow | factory | upload).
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
upload) buckets="sovra-uploads" ;;
*)
	echo "usage: start.sh mlflow|factory|upload" >&2
	exit 2
	;;
esac
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
umask 077
if [ "$owner" = upload ]; then
	# The identities are the committed declaration (upload-s3-identity.json, which
	# scripts/data_exposure_check.py inventories), with each key filled in from its secret file
	# by the shell itself (no command sees a key).
	identities=$(cat /etc/sovra/upload-s3-identity.json)
	api_access=$(secret sovra_s3_upload_api_access_key)
	identities=${identities//@UPLOAD_API_ACCESS_KEY@/$api_access}
	api_key=$(secret sovra_s3_upload_api_secret_key)
	identities=${identities//@UPLOAD_API_SECRET_KEY@/$api_key}
	reader_access=$(secret sovra_s3_upload_reader_access_key)
	identities=${identities//@UPLOAD_READER_ACCESS_KEY@/$reader_access}
	reader_key=$(secret sovra_s3_upload_reader_secret_key)
	identities=${identities//@UPLOAD_READER_SECRET_KEY@/$reader_key}
	# FTF-R008-P3c: the upload sweeper's own identity (its own credentials; sovra-uploads only).
	sweeper_access=$(secret sovra_s3_upload_sweeper_access_key)
	identities=${identities//@UPLOAD_SWEEPER_ACCESS_KEY@/$sweeper_access}
	sweeper_key=$(secret sovra_s3_upload_sweeper_secret_key)
	identities=${identities//@UPLOAD_SWEEPER_SECRET_KEY@/$sweeper_key}
	case "$identities" in
	*@UPLOAD_*) echo "upload identities: a key is not filled in" >&2; exit 1 ;;
	esac
	printf '%s\n' "$identities" > /tmp/s3-identities.json
	unset identities api_access api_key reader_access reader_key sweeper_access sweeper_key
else
	access=$(secret "sovra_s3_${owner}_access_key")
	key=$(secret "sovra_s3_${owner}_secret_key")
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
fi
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
if [ "$owner" = upload ]; then
	# The store's capacity, and so every abandoned multipart upload's bound until the upload
	# sweeper exists: 32 volumes of 512 MiB (16 GiB) on this instance's own volume.
	weed server -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 \
		-s3 -s3.port=8333 -s3.ip.bind=0.0.0.0 -s3.config=/tmp/s3-identities.json \
		-s3.cert.file="$cert" -s3.key.file="$pkey" \
		-master.volumeSizeLimitMB=512 -volume.max=32 &
	pid=$!
	trap 'kill -TERM "$pid"' TERM INT
	tries=0
	until wget -q -O /dev/null http://127.0.0.1:8888/; do
		tries=$((tries + 1))
		[ "$tries" -lt 120 ] || { echo "the filer did not start" >&2; exit 1; }
		sleep 1
	done
	if ! wget -q -O /dev/null "http://127.0.0.1:8888/buckets/${buckets}/"; then
		echo "s3.bucket.create -name ${buckets}" | weed shell -master=127.0.0.1:9333
	fi
	wait "$pid"
	exit $?
fi
exec weed server -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 \
	-s3 -s3.port=8333 -s3.ip.bind=0.0.0.0 -s3.config=/tmp/s3-identities.json \
	-master.volumeSizeLimitMB=64 -volume.max=64
