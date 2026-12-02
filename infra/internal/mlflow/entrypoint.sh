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

# `bucket` (the mlflow-bucket one-shot): create MLflow's artifact bucket on its own SeaweedFS
# instance with its own identity, then exit. The keys are read here, never written into the
# compose file (FTF-0803 refuses a shell substitution in a service definition).
if [ "${1:-}" = bucket ]; then
	AWS_ACCESS_KEY_ID=$(secret sovra_s3_mlflow_access_key)
	AWS_SECRET_ACCESS_KEY=$(secret sovra_s3_mlflow_secret_key)
	export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
	exec python3 -c "import boto3
s3 = boto3.client('s3', endpoint_url='http://seaweedfs-mlflow:8333', region_name='us-east-1')
names = [b['Name'] for b in s3.list_buckets().get('Buckets', [])]
'mlflow-artifacts' in names or s3.create_bucket(Bucket='mlflow-artifacts')"
fi
urlpart() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }

db_password=$(urlpart "$(secret sovra_db_mlflow)")
# Passed in the environment, never on the command line (a command line is visible to `ps`).
MLFLOW_BACKEND_STORE_URI="postgresql://mlflow:${db_password}@postgres:5432/mlflow"
export MLFLOW_BACKEND_STORE_URI

# Object storage: MLflow's own SeaweedFS instance, whose only identity is mlflow (mlflow-artifacts).
AWS_ACCESS_KEY_ID=$(secret sovra_s3_mlflow_access_key)
AWS_SECRET_ACCESS_KEY=$(secret sovra_s3_mlflow_secret_key)
export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
export MLFLOW_S3_ENDPOINT_URL=http://seaweedfs-mlflow:8333 AWS_DEFAULT_REGION=us-east-1

# Built-in authentication: no anonymous access, an admin from a secret, permissions in Postgres.
admin_password=$(secret sovra_mlflow_admin_password)
umask 077
cat > /tmp/mlflow-auth.ini <<INI
[mlflow]
default_permission = NO_PERMISSIONS
database_uri = postgresql://mlflow:${db_password}@postgres:5432/mlflow_auth
admin_username = sovra-admin
admin_password = ${admin_password}
authorization_function = mlflow.server.auth:authenticate_request_basic_auth
INI
export MLFLOW_AUTH_CONFIG_PATH=/tmp/mlflow-auth.ini
# The auth app's CSRF key; MLflow reads it only from the environment.
MLFLOW_FLASK_SERVER_SECRET_KEY=$(secret sovra_mlflow_flask_secret_key)
export MLFLOW_FLASK_SERVER_SECRET_KEY
unset admin_password

# Create or upgrade the auth store once, before the web workers start: several workers migrating
# a fresh auth database at the same time race, and a worker that loses fails the server's boot.
# The same step keeps the Factory's own MLflow user (FTF-R008-P1b): `sovra-factory`, not an admin,
# with the password from its secret (re-applied on every start, so a rotated secret takes effect).
# Under default_permission NO_PERMISSIONS it reaches only the experiments and models it creates.
MLFLOW_AUTH_DB_URI="postgresql://mlflow:${db_password}@postgres:5432/mlflow_auth" \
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
exec mlflow server \
	--app-name basic-auth \
	--artifacts-destination s3://mlflow-artifacts \
	--serve-artifacts \
	--host 0.0.0.0 --port 5000
