#!/bin/sh
# FTF-R008-P1b -- the Factory image's one entry point. The deployment picks the process with
# SOVRA_FACTORY_ROLE (FTF-0803: product services carry no compose `entrypoint`), so the same image
# runs the migration job, the bucket job, the API and the two command-line workers. Any other value
# stops the container: nothing runs by default.
set -eu
here=/srv/sovra/infra/internal/factory
role=${SOVRA_FACTORY_ROLE:-}
case "$role" in
api) exec /bin/sh "$here/api.sh" ;;
migrate) exec python "$here/migrate.py" ;;
buckets) exec python "$here/buckets.py" ;;
training | evaluation) exec /bin/sh "$here/worker.sh" "$role" "$@" ;;
*)
	echo "SOVRA_FACTORY_ROLE must be api, migrate, buckets, training or evaluation" >&2
	exit 2
	;;
esac
