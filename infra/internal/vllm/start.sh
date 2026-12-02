#!/bin/sh
# FTF-R008-P1b -- vLLM (pinned v0.34.0, the version workers/deploy/vllm_engine locks) serving one
# verified artifact from the read-only model volume. Every request needs the API key, read from a
# Docker secret into this process only (vLLM reads VLLM_API_KEY); it is never on the command line,
# so `ps` and `docker inspect` do not show it.
set -eu
VLLM_API_KEY=$(cat /run/secrets/sovra_vllm_api_key)
if [ -z "$VLLM_API_KEY" ]; then
	echo "secret sovra_vllm_api_key is empty" >&2
	exit 1
fi
export VLLM_API_KEY
exec vllm serve "$SOVRA_VLLM_MODEL_PATH" --host 0.0.0.0 --port 8000
