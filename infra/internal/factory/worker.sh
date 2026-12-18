#!/bin/sh
# FTF-R008-P1b -- a Factory worker command: `worker.sh training|evaluation <command> [args]` runs
# `python -m workers.<kind> <command>` (each worker is a command-line job its supervisor starts,
# not a daemon). It connects to Postgres as `sovra_worker` (FTF-R008-P3c: the workers no longer
# hold the API's grants) and to the Factory's own SeaweedFS instance
# with the factory identity. Credentials are read from Docker secret files into this process's
# environment only, under the names the workers read; none is in the image, a URL or a log.
set -eu
secret() {
	value=$(cat "/run/secrets/$1")
	if [ -z "$value" ]; then
		echo "secret $1 is empty" >&2
		exit 1
	fi
	printf '%s' "$value"
}
kind=${1:?usage: worker.sh training|evaluation <command> [args]}
shift
case "$kind" in
training | evaluation) ;;
*)
	echo "unknown worker $kind" >&2
	exit 2
	;;
esac
PGPASSWORD=$(secret sovra_db_sovra_worker)
access=$(secret sovra_s3_factory_access_key)
key=$(secret sovra_s3_factory_secret_key)
SOVRA_STORAGE_S3_ACCESS_KEY=$access
SOVRA_STORAGE_S3_SECRET_KEY=$key
SOVRA_EVALUATION_S3_ACCESS_KEY=$access
SOVRA_EVALUATION_S3_SECRET_KEY=$key
export PGPASSWORD SOVRA_STORAGE_S3_ACCESS_KEY SOVRA_STORAGE_S3_SECRET_KEY \
	SOVRA_EVALUATION_S3_ACCESS_KEY SOVRA_EVALUATION_S3_SECRET_KEY
if [ "$kind" = evaluation ]; then
	SOVRA_EVALUATION_S3_SSE_C_KEY=$(secret sovra_evaluation_sse_c_key)
	export SOVRA_EVALUATION_S3_SSE_C_KEY
fi
if [ "$kind" = training ] && [ "${1:-}" = training-job ]; then
	# FTF-0715-P3: the adapter package key, the training worker's own, read only by the command
	# that packages (`training-job run`); no other training command holds it.
	SOVRA_ADAPTER_PACKAGE_SSE_C_KEY=$(secret sovra_adapter_package_sse_c_key)
	export SOVRA_ADAPTER_PACKAGE_SSE_C_KEY
fi
cd /srv/sovra
exec python -m "workers.$kind" "$@"
