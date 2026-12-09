#!/bin/sh
# FTF-R008-P1b -- the Factory API (the front door's backend). It connects as `sovra_app` (the
# non-owner runtime role migration 0001 creates; FORCE row-level security binds it), never as the
# migration owner. Credentials are read from Docker secret files into this process's environment
# only, where the API reads them today (apps/api/app/main.py); none is in the image, a URL or a log.
set -eu
secret() {
	value=$(cat "/run/secrets/$1")
	if [ -z "$value" ]; then
		echo "secret $1 is empty" >&2
		exit 1
	fi
	printf '%s' "$value"
}
# TLS at the pod (FTF-R008-P2a, INTERNAL_PRODUCTION): with both SOVRA_API_TLS_CERT_FILE and
# SOVRA_API_TLS_KEY_FILE set, uvicorn serves only TLS on the port; one without the other, or a file
# that is missing, unreadable or empty, stops the start (never a silent plaintext fallback). With neither set
# (INTERNAL_COMPACT) it serves plain HTTP behind the organization's TLS terminator, as before.
cert=${SOVRA_API_TLS_CERT_FILE:-}
key=${SOVRA_API_TLS_KEY_FILE:-}
tls=""
if [ -n "$cert" ] || [ -n "$key" ]; then
	if [ -z "$cert" ] || [ -z "$key" ] || [ ! -r "$cert" ] || [ ! -r "$key" ] ||
		[ ! -s "$cert" ] || [ ! -s "$key" ]; then
		echo "SOVRA_API_TLS_CERT_FILE and SOVRA_API_TLS_KEY_FILE must both name non-empty files" >&2
		exit 1
	fi
	tls="--ssl-certfile $cert --ssl-keyfile $key"
fi
PGPASSWORD=$(secret sovra_db_sovra_app)
SOVRA_OIDC_CLIENT_SECRET_VALUE=$(secret sovra_oidc_client_secret)
SOVRA_SESSION_SIGNING_KEY_VALUE=$(secret sovra_session_signing_key)
export PGPASSWORD SOVRA_OIDC_CLIENT_SECRET_VALUE SOVRA_SESSION_SIGNING_KEY_VALUE
# FTF-R008-P2c-U: with an upload store configured, the API's own identity there (upload-api: read,
# list and write on the upload bucket only) from its secret files; one without the other stops the
# start. With none configured the upload routes answer 503 storage_not_configured, as before.
if [ -n "${SOVRA_UPLOAD_S3_ENDPOINT:-}" ]; then
	SOVRA_UPLOAD_S3_ACCESS_KEY=$(secret sovra_s3_upload_api_access_key)
	SOVRA_UPLOAD_S3_SECRET_KEY=$(secret sovra_s3_upload_api_secret_key)
	export SOVRA_UPLOAD_S3_ACCESS_KEY SOVRA_UPLOAD_S3_SECRET_KEY
fi
# The upload store's certificate is issued by the placement's own SeaweedFS CA (INTERNAL_COMPACT):
# the API's HTTPS clients trust the image's system CAs plus that CA, from one bundle built here
# (never written into the image). In the chart the pod's trust bundle already holds the provided
# stores' CA, and SOVRA_UPLOAD_CA_FILE is not set.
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
port=${SOVRA_API_PORT:-8080}
cd /srv/sovra/apps/api
# shellcheck disable=SC2086 # $tls is empty or two option pairs naming checked paths
exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$port" --proxy-headers \
	--no-server-header $tls
