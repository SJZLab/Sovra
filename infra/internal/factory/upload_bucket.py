"""FTF-R008-P2c-U -- the upload-bucket one-shot: the upload store's CORS rule, set and read back.

The browser PUTs the parts of a presigned URL straight to the upload store (the third front door),
so the store must answer the web UI's origin -- and no other -- on a CORS preflight. SeaweedFS
answers a preflight only from the bucket's own CORS configuration (its process-wide allowed-origins
flag answers none), so this job writes exactly one rule on every start:

    AllowedOrigin  exactly SOVRA_UPLOAD_ALLOWED_ORIGIN (the web front door's origin; no wildcard)
    AllowedMethod  PUT (a presigned part upload; nothing else is a browser call)
    AllowedHeader  content-type (the one header the browser adds; the length is the request's own)
    ExposeHeader   ETag (the part's ETag, which finalize does not trust but the client reports)
    MaxAgeSeconds  300

and reads it back: anything but exactly that rule exits 1 (fail closed; the API then does not
start, compose `depends_on`). It runs with the API's own identity (upload-api), the one identity
the store lets write the bucket's configuration; the bucket itself is created by the store
(infra/internal/seaweedfs/start.sh), so no identity needs Admin.

The keys are read from Docker secret files here, never from the compose file or a command line.
The store's health check proves it listens; this job waits, bounded (SOVRA_BUCKET_WAIT_SECONDS,
default 120), for a signed answer, and never prints a credential.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

RETRY_CODES = frozenset(
    {"InvalidAccessKeyId", "ServiceUnavailable", "SlowDown", "InternalError", "RequestTimeout"}
)
MAX_AGE_SECONDS = 300


def _secret(name: str) -> str:
    value = Path("/run/secrets", name).read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"secret {name} is empty")
    return value


def _origin(value: str) -> str:
    """One exact origin: scheme, host and optional port; no path, wildcard or second origin."""
    parts = urlsplit(value)
    if (
        not value.startswith(("http://", "https://"))
        or not parts.hostname
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or "@" in parts.netloc
        or "*" in value
        or "," in value
    ):
        raise SystemExit("SOVRA_UPLOAD_ALLOWED_ORIGIN must be one exact origin")
    return f"{parts.scheme}://{parts.netloc}"


def expected_rule(origin: str) -> dict[str, object]:
    return {
        "AllowedOrigins": [origin],
        "AllowedMethods": ["PUT"],
        "AllowedHeaders": ["content-type"],
        "ExposeHeaders": ["ETag"],
        "MaxAgeSeconds": MAX_AGE_SECONDS,
    }


def _reason(exc: BaseException) -> tuple[str, bool]:
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        return f"{code or 'ClientError'} (HTTP {status})", code in RETRY_CODES or status >= 500
    return type(exc).__name__, isinstance(exc, BotoCoreError | OSError)


def main() -> int:
    endpoint = os.environ.get("SOVRA_UPLOAD_S3_ENDPOINT", "")
    bucket = os.environ.get("SOVRA_UPLOAD_S3_BUCKET", "")
    if not endpoint.startswith("https://") or not bucket:
        raise SystemExit("SOVRA_UPLOAD_S3_ENDPOINT (https) and SOVRA_UPLOAD_S3_BUCKET must be set")
    origin = _origin(os.environ.get("SOVRA_UPLOAD_ALLOWED_ORIGIN", ""))
    rule = expected_rule(origin)
    bound = float(os.environ.get("SOVRA_BUCKET_WAIT_SECONDS", "120"))
    s3 = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=os.environ.get("SOVRA_UPLOAD_S3_REGION", "us-east-1"),
        aws_access_key_id=_secret("sovra_s3_upload_api_access_key"),
        aws_secret_access_key=_secret("sovra_s3_upload_api_secret_key"),
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )
    deadline = time.monotonic() + bound
    while True:
        try:
            s3.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": [rule]})
            got = s3.get_bucket_cors(Bucket=bucket).get("CORSRules", [])
            break
        except (ClientError, BotoCoreError, OSError) as exc:
            reason, retry = _reason(exc)
            print(f"upload store not ready: {reason}", flush=True)
            if not retry or time.monotonic() > deadline:
                print(f"giving up: {reason}", file=sys.stderr)
                return 1
            time.sleep(2)
    stripped = [{k: v for k, v in r.items() if k != "ID"} for r in got]
    if stripped != [rule]:
        print("the upload store's CORS rule is not exactly the web origin's", file=sys.stderr)
        return 1
    print(f"upload store CORS: PUT from {origin} only", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
