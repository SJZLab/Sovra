#!/bin/sh
# FTF-R008-P1b -- the Factory image's one entry point. The deployment picks the process with
# SOVRA_FACTORY_ROLE (FTF-0803: product services carry no compose `entrypoint`), so the same image
# runs the migration job, the bucket job, the API, the two command-line workers and the orphan
# sweeper (FTF-0809-P3). Any other value
# stops the container: nothing runs by default.
set -eu
here=/srv/sovra/infra/internal/factory
role=${SOVRA_FACTORY_ROLE:-}
case "$role" in
api) exec /bin/sh "$here/api.sh" ;;
migrate) exec python "$here/migrate.py" ;;
buckets) exec python "$here/buckets.py" ;;
training | evaluation) exec /bin/sh "$here/worker.sh" "$role" "$@" ;;
sweeper) exec /bin/sh "$here/sweeper.sh" ;;
*)
	echo "SOVRA_FACTORY_ROLE must be api, migrate, buckets, training, evaluation or sweeper" >&2
	exit 2
	;;
esac
