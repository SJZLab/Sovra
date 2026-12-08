#!/bin/sh
# FTF-R008 -- start MLflow with its own database role, its own object-store identity and its
# built-in authentication on, every credential read from a Docker secret file (never the
# environment, the compose file or this repository). A missing or empty secret stops the start.
set -eu

secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}

# The placement's settings (FTF-R008-P2a2a). Unset, each keeps the compact placement's value; set
# but empty is a misconfiguration and stops the start (fail closed), never "use the default".
setting() {
	if eval "[ \"\${$1+set}\" = set ]"; then
		eval "value=\$$1"
		[ -n "$value" ] || { echo "$1 is set but empty" >&2; exit 1; }
		printf '%s' "$value"
	else
		printf '%s' "$2"
	fi
}
db_host=$(setting SOVRA_MLFLOW_DB_HOST postgres)
db_port=$(setting SOVRA_MLFLOW_DB_PORT 5432)
s3_endpoint=$(setting SOVRA_MLFLOW_S3_ENDPOINT http://seaweedfs-mlflow:8333)
allowed_host=$(setting SOVRA_MLFLOW_ALLOWED_HOST mlflow:5000)
listen_port=$(setting SOVRA_MLFLOW_PORT 5000)
case "$db_port$listen_port" in *[!0-9]*) echo "SOVRA_MLFLOW_DB_PORT and SOVRA_MLFLOW_PORT must be numbers" >&2; exit 1 ;; esac
# TLS at the listener (INTERNAL_PRODUCTION): both files or neither; one without the other stops it.
tls_cert="${SOVRA_MLFLOW_TLS_CERT_FILE:-}"
tls_key="${SOVRA_MLFLOW_TLS_KEY_FILE:-}"
if [ -n "$tls_cert$tls_key" ] && { [ ! -s "$tls_cert" ] || [ ! -r "$tls_key" ] || [ ! -s "$tls_key" ]; }; then
	echo "SOVRA_MLFLOW_TLS_CERT_FILE and SOVRA_MLFLOW_TLS_KEY_FILE must both name non-empty files" >&2
	exit 1
fi
export SOVRA_MLFLOW_S3_ENDPOINT="$s3_endpoint"

# `bucket` (the mlflow-bucket one-shot): create MLflow's artifact bucket on its own SeaweedFS
# instance with its own identity, waiting (bounded) until the storage answers a signed request;
# bucket.py reads the keys from the secret files itself and prints every attempt's reason.
if [ "${1:-}" = bucket ]; then
	exec python3 /opt/mlflow/bucket.py
fi
# The value reaches Python in its environment, never on its command line.
urlpart() { SOVRA_Q_VALUE="$1" python3 -c 'import os, urllib.parse; print(urllib.parse.quote(os.environ["SOVRA_Q_VALUE"], safe=""))'; }

db_password=$(secret sovra_db_mlflow)
db_password=$(urlpart "$db_password")
# Passed in the environment, never on the command line (a command line is visible to `ps`).
MLFLOW_BACKEND_STORE_URI="postgresql://mlflow:${db_password}@${db_host}:${db_port}/mlflow"
export MLFLOW_BACKEND_STORE_URI

# Object storage: MLflow's own SeaweedFS instance, whose only identity is mlflow (mlflow-artifacts).
AWS_ACCESS_KEY_ID=$(secret sovra_s3_mlflow_access_key)
AWS_SECRET_ACCESS_KEY=$(secret sovra_s3_mlflow_secret_key)
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
export MLFLOW_S3_ENDPOINT_URL="$s3_endpoint" AWS_DEFAULT_REGION=us-east-1

# Built-in authentication: no anonymous access, an admin from a secret, permissions in Postgres.
admin_password=$(secret sovra_mlflow_admin_password)
umask 077
cat > /tmp/mlflow-auth.ini <<INI
[mlflow]
default_permission = NO_PERMISSIONS
database_uri = postgresql://mlflow:${db_password}@${db_host}:${db_port}/mlflow_auth
admin_username = sovra-admin
admin_password = ${admin_password}
authorization_function = mlflow.server.auth:authenticate_request_basic_auth
INI
export MLFLOW_AUTH_CONFIG_PATH=/tmp/mlflow-auth.ini
# The auth app's CSRF key; MLflow reads it only from the environment.
MLFLOW_FLASK_SERVER_SECRET_KEY=$(secret sovra_mlflow_flask_secret_key)
export MLFLOW_FLASK_SERVER_SECRET_KEY
# FTF-R008-P1-F2: MLflow 3.18 keeps a credential store for its AI Gateway, keyed by a public
# default passphrase unless one is set. The gateway is switched off (a second inference gateway
# beside LiteLLM is not allowed) and the gate denies its routes to everyone; the passphrase still
# comes from its own secret, so nothing is ever encrypted under the default.
MLFLOW_CRYPTO_KEK_PASSPHRASE=$(secret sovra_mlflow_kek_passphrase)
export MLFLOW_CRYPTO_KEK_PASSPHRASE MLFLOW_ENABLE_AI_GATEWAY=false
# The gate's identities and the Factory's own model-source prefix (its sovra-* buckets; never
# MLflow's artifact store, which the gate refuses at start).
export SOVRA_MLFLOW_ADMIN_USER=sovra-admin SOVRA_MLFLOW_FACTORY_USER=sovra-factory
export SOVRA_MLFLOW_FACTORY_SOURCE_PREFIXES=s3://sovra- SOVRA_MLFLOW_ARTIFACT_ROOT=s3://mlflow-artifacts
unset admin_password

# Create or upgrade the auth store once, before the web workers start: several workers migrating
# a fresh auth database at the same time race, and a worker that loses fails the server's boot.
# The same step keeps the Factory's own MLflow user (FTF-R008-P1b): `sovra-factory`, not an admin,
# with the password from its secret (re-applied on every start, so a rotated secret takes effect).
# Under default_permission NO_PERMISSIONS it reaches only the experiments and models it creates.
MLFLOW_AUTH_DB_URI="postgresql://mlflow:${db_password}@${db_host}:${db_port}/mlflow_auth" \
	SOVRA_FACTORY_PW="$(secret sovra_mlflow_factory_password)" python3 -c '
import os
from mlflow.server.auth.sqlalchemy_store import SqlAlchemyStore
store = SqlAlchemyStore()
store.init_db(os.environ["MLFLOW_AUTH_DB_URI"])
pw = os.environ["SOVRA_FACTORY_PW"]
if store.has_user("sovra-factory"):
    store.update_user("sovra-factory", password=pw, is_admin=False)
else:
    store.create_user("sovra-factory", pw, is_admin=False)
'
unset db_password
# --allowed-hosts: MLflow 3.18 refuses any Host header outside it (DNS-rebinding guard; the default
# is localhost and private addresses). Exactly the one name the placement uses: mlflow:5000.
# `sovra-gate` is MLflow's basic-auth app behind the deployment's default-deny gate
# (gate/sovra_mlflow_gate.py): a route outside its pinned policy is refused before MLflow sees it.
if [ -n "$tls_cert" ]; then
	set -- --uvicorn-opts "--ssl-certfile $tls_cert --ssl-keyfile $tls_key"
else
	set --
fi
exec mlflow server \
	--app-name sovra-gate \
	--allowed-hosts "$allowed_host" \
	--artifacts-destination s3://mlflow-artifacts \
	--serve-artifacts \
	--host 0.0.0.0 --port "$listen_port" "$@"
