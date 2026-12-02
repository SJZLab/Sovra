#!/bin/sh
# FTF-R008 -- SeaweedFS S3 with one identity per component, built at start from Docker secrets.
# No anonymous identity: an unsigned request is refused. Each identity is limited to its own
# buckets: `mlflow` to mlflow-artifacts; `factory` to the Factory's tenant buckets (sovra-*).
set -eu
secret() {
	value=$(cat "/run/secrets/$1")
	[ -n "$value" ] || { echo "secret $1 is empty" >&2; exit 1; }
	printf '%s' "$value"
}
umask 077
cat > /tmp/s3-identities.json <<JSON
{
  "identities": [
    {
      "name": "mlflow",
      "credentials": [{"accessKey": "$(secret sovra_s3_mlflow_access_key)", "secretKey": "$(secret sovra_s3_mlflow_secret_key)"}],
      "actions": ["Admin:mlflow-artifacts", "Read:mlflow-artifacts", "Write:mlflow-artifacts", "List:mlflow-artifacts", "Tagging:mlflow-artifacts"]
    },
    {
      "name": "factory",
      "credentials": [{"accessKey": "$(secret sovra_s3_factory_access_key)", "secretKey": "$(secret sovra_s3_factory_secret_key)"}],
      "actions": ["Admin:sovra-*", "Read:sovra-*", "Write:sovra-*", "List:sovra-*", "Tagging:sovra-*"]
    }
  ]
}
JSON
exec weed server -dir=/data -s3 -s3.port=8333 -s3.config=/tmp/s3-identities.json \
	-master.volumeSizeLimitMB=64
