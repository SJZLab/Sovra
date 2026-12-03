"""FTF-R008-P1b -- the factory-buckets one-shot: create the Factory's buckets on its own SeaweedFS.

Runs in the Factory image (SOVRA_FACTORY_ROLE=buckets) with the factory identity, the only identity
its SeaweedFS instance has. The keys are read from Docker secret files here, never written into the
compose file or a command line. Idempotent: an existing bucket is left as it is.

The storage health check proves the S3 gateway listens, not that a signed request succeeds, so this
job waits, bounded, for an authenticated answer: it retries while the storage is not reachable or
not ready (connection errors, 5xx, an identity not loaded yet), printing each attempt's reason, and
stops at once on any other refusal. Past SOVRA_BUCKET_WAIT_SECONDS (default 120) it exits 1 with
the last reason. No credential is ever printed.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

BUCKETS = ("sovra-training", "sovra-evaluation")
# The Factory's object store: the compact placement's own SeaweedFS over HTTP on its internal
# network, or (INTERNAL_PRODUCTION) the endpoint the workers use, over HTTPS verified against
# AWS_CA_BUNDLE. Read from the same settings the training worker reads.
_ENDPOINT_PARTS = {
    "SOVRA_STORAGE_S3_SCHEME": "http",
    "SOVRA_STORAGE_S3_HOST": "seaweedfs-factory",
    "SOVRA_STORAGE_S3_PORT": "8333",
}


def _endpoint(environ: dict[str, str]) -> str:
    """The object store URL. Unset parts keep the compact values; a part that is set but empty,
    a scheme other than http/https or a non-numeric port is refused (fail closed)."""
    parts = {}
    for name, default in _ENDPOINT_PARTS.items():
        value = environ.get(name, default)
        if not value:
            raise SystemExit(f"{name} is set but empty")
        parts[name] = value
    scheme = parts["SOVRA_STORAGE_S3_SCHEME"]
    port = parts["SOVRA_STORAGE_S3_PORT"]
    if scheme not in ("http", "https") or not port.isdigit():
        raise SystemExit("SOVRA_STORAGE_S3_SCHEME must be http or https and the port a number")
    return f"{scheme}://{parts['SOVRA_STORAGE_S3_HOST']}:{port}"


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
        endpoint_url=_endpoint(dict(os.environ)),
        region_name="us-east-1",
        aws_access_key_id=_secret("sovra_s3_factory_access_key"),
        aws_secret_access_key=_secret("sovra_s3_factory_secret_key"),
        config=Config(retries={"max_attempts": 1}, connect_timeout=3, read_timeout=5),
    )
    deadline = time.monotonic() + bound
    attempt, delay, last = 0, 1.0, "no attempt"
    while True:
        attempt += 1
        try:
            names = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
            for bucket in BUCKETS:
                if bucket not in names:
                    s3.create_bucket(Bucket=bucket)
            print(f"factory-buckets: {', '.join(BUCKETS)} present (attempt {attempt})", flush=True)
            return 0
        except (BotoCoreError, ClientError, OSError) as exc:
            last, retry = _reason(exc)
            print(f"factory-buckets: attempt {attempt}: {last}", file=sys.stderr, flush=True)
            if not retry:
                print(
                    f"factory-buckets: refused, not retrying: {last}", file=sys.stderr, flush=True
                )
                return 1
        if time.monotonic() + delay > deadline:
            print(
                f"factory-buckets: storage not usable within {bound:g}s: {last}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        time.sleep(delay)
        delay = min(delay * 2, 5.0)


if __name__ == "__main__":
    sys.exit(main())
