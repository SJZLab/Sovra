#!/usr/bin/env python3
"""FTF-H027-P4a -- the real storage client goes through the declared boundary (real SeaweedFS).

Runs in the storage-semantics-integration job right after FTF-R017's own suite,
against the same live SeaweedFS fixture, with SOVRA_PRIVATE_BOUNDARY set to the
committed infra/policies/private_data_plane.yaml (object store 127.0.0.1:8333
declared on the data, training and registry surfaces).

  1. The process boundary is the committed one, and S3Client picks it up by default.
  2. A real bucket/object round trip (put, get, stream_object,
     stream_object_windows over a 3 MiB object) works through
     `open_boundary_stream`. `open_boundary_stream` is wrapped with a counter, so
     every request is proven to have gone through it, not around it.
  3. The same fixture under a spelling the boundary does not declare (`localhost`),
     and the declared endpoint used on a surface that does not declare it (judge),
     are refused by FTF-0901 before any request: the counter does not move and the
     object store records nothing new.

A missing environment variable or an unreachable fixture FAILS this script, never skips it.
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security.privacy_boundary import runtime_private_boundary  # noqa: E402
from packages.security.security_profile_enforcement import RouteBlockedByProfileError  # noqa: E402

import app.services.storage_semantics_client as client_module  # noqa: E402
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint  # noqa: E402

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _ensure_fixture() -> None:
    """The R017 suite before this step stops the compose `s3` service on exit, so
    boot it again (the same compose file and service) and wait for a real HTTP
    answer. A fixture that never answers FAILS this script."""
    import subprocess
    import time
    import urllib.error
    import urllib.request

    def answers() -> bool:
        try:
            urllib.request.urlopen("http://127.0.0.1:8333/", timeout=3)  # noqa: S310
            return True
        except urllib.error.HTTPError:
            return True  # any real HTTP status means the server is up
        except OSError:
            return False

    if answers():
        return
    subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(ROOT / "infra/docker/docker-compose.yml"),
            "up",
            "-d",
            "s3",
        ],
        check=True,
    )
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if answers():
            return
        time.sleep(2)
    print("FTF-H027-P4a integration: SeaweedFS never answered -- FAILING, not skipping")
    sys.exit(1)


def main() -> None:
    if not os.environ.get("SOVRA_PRIVATE_BOUNDARY"):
        print("FTF-H027-P4a integration: SOVRA_PRIVATE_BOUNDARY unset -- FAILING, not skipping")
        sys.exit(1)
    _ensure_fixture()
    boundary = runtime_private_boundary()
    check(
        "FTF-H027-P4-INT",
        "the committed boundary is the process boundary",
        boundary is not None and boundary.boundary_id == "sovra-local-stack",
    )
    calls: list[str] = []
    real_open = client_module.open_boundary_stream

    def counting_open(*args, **kwargs):
        calls.append(str(args[1]))
        return real_open(*args, **kwargs)

    client_module.open_boundary_stream = counting_open
    sockets: list[str] = []
    real_socket_open = pb._open

    def counting_socket_open(url, endpoint, *args, **kwargs):
        sockets.append(endpoint.name)
        return real_socket_open(url, endpoint, *args, **kwargs)

    pb._open = counting_socket_open
    creds = S3Credentials(
        os.environ.get("SOVRA_STORAGE_S3_ACCESS_KEY", "sovra-local-test-access-key"),
        os.environ.get("SOVRA_STORAGE_S3_SECRET_KEY", "sovra_local_dev_only_secret_key_1234"),
    )
    client = S3Client(S3Endpoint("http", "127.0.0.1", 8333), creds, timeout_seconds=30)
    check(
        "FTF-H027-P4-INT",
        "S3Client picks up the process boundary by default",
        client._boundary is boundary,
    )
    bucket = f"h027-p4a-{uuid.uuid4().hex[:12]}"
    payload = os.urandom(3 * 1024 * 1024 + 17)
    client.create_bucket(bucket)
    client.put_object(bucket, "obj.bin", payload)
    body, _ = client.get_object(bucket, "obj.bin")
    streamed = b"".join(client.stream_object(bucket, "obj.bin", chunk_size=256 * 1024))
    windows = b"".join(client.stream_object_windows(bucket, "obj.bin", window_bytes=1024 * 1024))
    check(
        "FTF-H027-P4-INT",
        "put/get/stream/windows round-trip the real 3 MiB object",
        body == payload and streamed == payload and windows == payload,
    )
    check(
        "FTF-H027-P4-INT",
        "every request went through open_boundary_stream on the data surface",
        len(calls) >= 7 and set(calls) == {"data"},
    )
    print(f"routed requests: {len(calls)}")
    before = len(sockets)
    for c, why in (
        (S3Client(S3Endpoint("http", "localhost", 8333), creds), "undeclared spelling (localhost)"),
        (
            S3Client(S3Endpoint("http", "127.0.0.1", 8333), creds, surface="judge"),
            "declared endpoint on the judge surface",
        ),
    ):
        refused = False
        try:
            c.get_object(bucket, "obj.bin")
        except RouteBlockedByProfileError:
            refused = True
        check("FTF-H027-P4-INT", f"refused by FTF-0901 before any request: {why}", refused)
    check(
        "FTF-H027-P4-INT",
        "the refused calls opened no connection at all",
        len(sockets) == before and before >= 7 and set(sockets) == {"object-store"},
    )
    client.delete_object(bucket, "obj.bin")
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4a integration: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print("FTF-H027-P4a integration: all checks passed")


if __name__ == "__main__":
    main()
