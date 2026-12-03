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
port=${SOVRA_API_PORT:-8080}
cd /srv/sovra/apps/api
# shellcheck disable=SC2086 # $tls is empty or two option pairs naming checked paths
exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port "$port" --proxy-headers \
	--no-server-header $tls
