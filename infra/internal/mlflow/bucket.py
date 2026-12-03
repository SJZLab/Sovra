"""FTF-R008 -- the mlflow-bucket one-shot: MLflow's artifact bucket on its own SeaweedFS instance.

The storage health check proves the S3 gateway listens; it cannot prove a signed request succeeds
(the SeaweedFS image has no tool to sign one without a new component). So this job waits, bounded,
for an authenticated answer: it retries while the storage is not reachable or not ready (connection
errors, 5xx, an identity the gateway has not loaded yet) and prints each attempt's reason; any
other refusal stops it at once. Past SOVRA_BUCKET_WAIT_SECONDS (default 120) it exits 1 with the
last reason. The keys come from Docker secret files and are never printed.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

BUCKET = "mlflow-artifacts"
# The entrypoint resolves SOVRA_MLFLOW_S3_ENDPOINT (unset: the compact placement's own SeaweedFS;
# set but empty: refused there) and exports it; the CA for https comes from AWS_CA_BUNDLE.
ENDPOINT = os.environ.get("SOVRA_MLFLOW_S3_ENDPOINT", "http://seaweedfs-mlflow:8333")
# The storage is up but not yet usable: these are worth waiting for. Anything else is final.
RETRY_CODES = frozenset(
    {"InvalidAccessKeyId", "ServiceUnavailable", "SlowDown", "InternalError", "RequestTimeout"}
)


def _secret(name: str) -> str:
    value = Path("/run/secrets", name).read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"secret {name} is empty")
    return value


def _reason(exc: BaseException) -> tuple[str, bool]:
    """(printable reason, worth retrying). Never includes a credential."""
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        return f"{code or 'ClientError'} (HTTP {status})", code in RETRY_CODES or status >= 500
    return type(exc).__name__, isinstance(exc, BotoCoreError | OSError)


def main() -> int:
    bound = float(os.environ.get("SOVRA_BUCKET_WAIT_SECONDS", "120"))
    s3 = boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name="us-east-1",
        aws_access_key_id=_secret("sovra_s3_mlflow_access_key"),
        aws_secret_access_key=_secret("sovra_s3_mlflow_secret_key"),
        config=Config(retries={"max_attempts": 1}, connect_timeout=3, read_timeout=5),
    )
    deadline = time.monotonic() + bound
    attempt, delay, last = 0, 1.0, "no attempt"
    while True:
        attempt += 1
        try:
            names = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
            if BUCKET not in names:
                s3.create_bucket(Bucket=BUCKET)
            print(f"mlflow-bucket: {BUCKET} present (attempt {attempt})", flush=True)
            return 0
        except (BotoCoreError, ClientError, OSError) as exc:
            last, retry = _reason(exc)
            print(f"mlflow-bucket: attempt {attempt}: {last}", file=sys.stderr, flush=True)
            if not retry:
                print(f"mlflow-bucket: refused, not retrying: {last}", file=sys.stderr, flush=True)
                return 1
        if time.monotonic() + delay > deadline:
            print(
                f"mlflow-bucket: storage not usable within {bound:g}s: {last}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        time.sleep(delay)
        delay = min(delay * 2, 5.0)


if __name__ == "__main__":
    sys.exit(main())
