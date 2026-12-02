"""FTF-R008-P1b -- the factory-buckets one-shot: create the Factory's buckets on its own SeaweedFS.

Runs in the Factory image (SOVRA_FACTORY_ROLE=buckets) with the factory identity, the only identity
its SeaweedFS instance has. The keys are read from Docker secret files here, never written into the
compose file or a command line. Idempotent: an existing bucket is left as it is.
"""

from __future__ import annotations

import sys
from pathlib import Path

import boto3

BUCKETS = ("sovra-training", "sovra-evaluation")
ENDPOINT = "http://seaweedfs-factory:8333"


def _secret(name: str) -> str:
    value = Path("/run/secrets", name).read_text(encoding="utf-8").strip()
    if not value:
        raise SystemExit(f"secret {name} is empty")
    return value


def main() -> int:
    s3 = boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name="us-east-1",
        aws_access_key_id=_secret("sovra_s3_factory_access_key"),
        aws_secret_access_key=_secret("sovra_s3_factory_secret_key"),
    )
    names = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    for bucket in BUCKETS:
        if bucket not in names:
            s3.create_bucket(Bucket=bucket)
    print(f"factory-buckets: {', '.join(BUCKETS)} present")
    return 0


if __name__ == "__main__":
    sys.exit(main())
