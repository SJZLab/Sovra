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
PGPASSWORD=$(secret sovra_db_sovra_app)
SOVRA_OIDC_CLIENT_SECRET_VALUE=$(secret sovra_oidc_client_secret)
SOVRA_SESSION_SIGNING_KEY_VALUE=$(secret sovra_session_signing_key)
export PGPASSWORD SOVRA_OIDC_CLIENT_SECRET_VALUE SOVRA_SESSION_SIGNING_KEY_VALUE
cd /srv/sovra/apps/api
exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8080 --proxy-headers --no-server-header
