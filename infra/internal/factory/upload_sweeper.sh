#!/bin/sh
# FTF-R008-P3c -- the upload sweeper, an independent periodic process (Section 67.5: an abandoned
# upload lives at most 24 hours; nothing in the bucket configuration enforces it). One sweep
# (apps/api/app/datasets/upload_sweeper.py) every SOVRA_UPLOAD_SWEEP_EVERY_SECONDS (default 900).
# It connects to Postgres as `sovra_upload_sweeper`, which may read only the id, tenant and expiry
# columns that date an upload (migration 0069), and to the upload store with its own identity (list
# and write on the upload bucket only; SeaweedFS lists multipart uploads only for Read). A sweep that fails, cannot date an upload or ends its
# page budget early stops the process with the sweep's own code, so the restart policy and the
# container state show it (Law 17); it is never reported as a clean pass.
set -eu
secret() {
	value=$(cat "/run/secrets/$1")
	if [ -z "$value" ]; then
		echo "secret $1 is empty" >&2
		exit 1
	fi
	printf '%s' "$value"
}
every=${SOVRA_UPLOAD_SWEEP_EVERY_SECONDS:-900}
case "$every" in
'' | *[!0-9]*) echo "SOVRA_UPLOAD_SWEEP_EVERY_SECONDS must be a whole number of seconds" >&2; exit 2 ;;
esac
if [ "$every" -lt 60 ] || [ "$every" -gt 3600 ]; then
	echo "SOVRA_UPLOAD_SWEEP_EVERY_SECONDS must be between 60 and 3600" >&2
	exit 2
fi
PGPASSWORD=$(secret sovra_db_sovra_upload_sweeper)
SOVRA_UPLOAD_S3_ACCESS_KEY=$(secret sovra_s3_upload_sweeper_access_key)
SOVRA_UPLOAD_S3_SECRET_KEY=$(secret sovra_s3_upload_sweeper_secret_key)
export PGPASSWORD SOVRA_UPLOAD_S3_ACCESS_KEY SOVRA_UPLOAD_S3_SECRET_KEY
# The compact placement's upload store is certified by its own SeaweedFS CA: trust the system CAs
# plus that one, from a bundle built here. In the chart the pod's bundle already holds it.
if [ -n "${SOVRA_UPLOAD_CA_FILE:-}" ]; then
	if [ ! -s "$SOVRA_UPLOAD_CA_FILE" ]; then
		echo "SOVRA_UPLOAD_CA_FILE must name a non-empty file" >&2
		exit 1
	fi
	system=$(python -c 'import ssl; print(ssl.get_default_verify_paths().openssl_cafile)')
	cat "$system" "$SOVRA_UPLOAD_CA_FILE" > /tmp/sovra-ca-bundle.crt
	SSL_CERT_FILE=/tmp/sovra-ca-bundle.crt
	export SSL_CERT_FILE
fi
cd /srv/sovra/apps/api
# SOVRA_UPLOAD_SWEEP_ONCE=1: one sweep, exiting with its code (an operator's own scheduler, or a
# check that runs one sweep on demand).
if [ "${SOVRA_UPLOAD_SWEEP_ONCE:-}" = 1 ]; then
	exec python -m app.datasets.upload_sweeper
fi
while :; do
	code=0
	python -m app.datasets.upload_sweeper || code=$?
	if [ "$code" -ne 0 ]; then
		echo "upload sweeper: sweep ended with code $code; stopping so it is seen" >&2
		exit "$code"
	fi
	sleep "$every"
done
