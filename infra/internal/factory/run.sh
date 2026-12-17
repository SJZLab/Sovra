#!/bin/sh
# FTF-R008-P1b -- the Factory image's one entry point. The deployment picks the process with
# SOVRA_FACTORY_ROLE (FTF-0803: product services carry no compose `entrypoint`), so the same image
# runs the migration job, the bucket jobs (FTF-R008-P2c-U: the upload store's CORS rule), the API, the two command-line workers and the orphan
# sweeper (FTF-0809-P3). Any other value
# stops the container: nothing runs by default.
set -eu
here=/srv/sovra/infra/internal/factory
role=${SOVRA_FACTORY_ROLE:-}
case "$role" in
api) exec /bin/sh "$here/api.sh" ;;
migrate) exec python "$here/migrate.py" ;;
buckets) exec python "$here/buckets.py" ;;
upload-bucket) exec python "$here/upload_bucket.py" ;;
training | evaluation) exec /bin/sh "$here/worker.sh" "$role" "$@" ;;
sweeper) exec /bin/sh "$here/sweeper.sh" ;;
# FTF-0801: the workflow worker's commands (workers/workflow/__main__.py); it holds no database or
# store credential in this slice, only its own Temporal client certificate.
workflow) cd /srv/sovra && exec python -m workers.workflow "$@" ;;
*)
	echo "SOVRA_FACTORY_ROLE must be api, migrate, buckets, upload-bucket, training, evaluation, sweeper or workflow" >&2
	exit 2
	;;
esac
