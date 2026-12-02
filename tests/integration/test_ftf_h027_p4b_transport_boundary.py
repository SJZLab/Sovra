#!/usr/bin/env python3
"""FTF-H027-P4b -- the training probe and both artifact transports through the boundary.

Runs in the storage-semantics-integration job after the P4a step, against the same live
SeaweedFS fixture (booted here when it is not answering), with SOVRA_PRIVATE_BOUNDARY set
to the committed infra/policies/private_data_plane.yaml (object store 127.0.0.1:8333
declared on data, training and registry).

  1. The training object-store probe (FTF-0705) round-trips a real object through the
     boundary on the `training` surface.
  2. The private S3 artifact resolver (FTF-0303) reads a real object on `registry`, and
     base artifact loading (FTF-0706) reads it on `training`, each through the boundary.
  3. The same fixture under the undeclared `localhost` spelling is refused by all three,
     each with its typed refusal (`object_store_outside_boundary`, H006
     `OutboundPolicyError`), and no connection is opened.

`open_boundary_stream` and the boundary's socket stage are wrapped with counters, so
routing is proven, not assumed. A missing environment variable or an unreachable
fixture FAILS this script, never skips it.
"""

from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402
from workers.training import base_artifact_loading, object_store_probe  # noqa: E402
from workers.training.nvidia_environment_validation import ObjectStoreFailure  # noqa: E402

from app.artifacts import private_s3_artifact_resolver as s3_resolver  # noqa: E402
from app.services.storage_semantics_client import (  # noqa: E402
    S3Client,
    S3Credentials,
    S3Endpoint,
    sign_request,
)

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _ensure_fixture() -> None:
    def answers() -> bool:
        try:
            urllib.request.urlopen("http://127.0.0.1:8333/", timeout=3)  # noqa: S310
            return True
        except urllib.error.HTTPError:
            return True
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
    print("FTF-H027-P4b integration: SeaweedFS never answered -- FAILING, not skipping")
    sys.exit(1)


def main() -> None:
    if not os.environ.get("SOVRA_PRIVATE_BOUNDARY"):
        print("FTF-H027-P4b integration: SOVRA_PRIVATE_BOUNDARY unset -- FAILING, not skipping")
        sys.exit(1)
    _ensure_fixture()
    boundary = pb.runtime_private_boundary()
    check(
        "FTF-H027-P4B-INT",
        "the committed boundary is the process boundary",
        boundary is not None and boundary.boundary_id == "sovra-local-stack",
    )
    calls: list[str] = []
    sockets: list[str] = []
    real_open = pb.open_boundary_stream
    real_socket_open = pb._open

    def counting_open(*args, **kwargs):
        calls.append(str(args[1]))
        return real_open(*args, **kwargs)

    def counting_socket_open(url, endpoint, *args, **kwargs):
        sockets.append(endpoint.name)
        return real_socket_open(url, endpoint, *args, **kwargs)

    pb.open_boundary_stream = counting_open
    pb._open = counting_socket_open
    creds = S3Credentials(
        os.environ.get("SOVRA_STORAGE_S3_ACCESS_KEY", "sovra-local-test-access-key"),
        os.environ.get("SOVRA_STORAGE_S3_SECRET_KEY", "sovra_local_dev_only_secret_key_1234"),
    )
    store = S3Client(S3Endpoint("http", "127.0.0.1", 8333), creds, timeout_seconds=30)
    bucket = f"h027-p4b-{uuid.uuid4().hex[:12]}"
    payload = os.urandom(2 * 1024 * 1024 + 3)
    store.create_bucket(bucket)
    store.put_object(bucket, "model.bin", payload)

    def probe_client(host: str) -> object_store_probe.S3ProbeClient:
        return object_store_probe.S3ProbeClient(
            scheme="http",
            host=host,
            port=8333,
            region="us-east-1",
            access_key=creds.access_key,
            secret_key=creds.secret_key,
            timeout_seconds=30,
        )

    before = len(calls)
    object_store_probe.S3RoundTripProbe(client=probe_client("127.0.0.1"), bucket=bucket).round_trip(
        "probe.bin", b"probe-body"
    )
    check(
        "FTF-H027-P4B-INT",
        "the training probe round-trips through the boundary on training",
        len(calls) > before and set(calls[before:]) == {"training"},
    )
    policy = ConnectionPolicy(
        name="int",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({8333}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    )
    for module, surface in ((s3_resolver, "registry"), (base_artifact_loading, "training")):
        signed = sign_request(
            method="GET",
            endpoint=S3Endpoint("http", "127.0.0.1", 8333),
            credentials=creds,
            canonical_uri=f"/{bucket}/model.bin",
        )
        before = len(calls)
        response = module._fetch_in_boundary(signed.url, policy, headers=dict(signed.headers))
        check(
            "FTF-H027-P4B-INT",
            f"{module.__name__} reads the real artifact on {surface}",
            response.status == 200 and response.body == payload and calls[before:] == [surface],
        )
    refused_before = len(sockets)
    refusals = 0
    try:
        object_store_probe.S3RoundTripProbe(
            client=probe_client("localhost"), bucket=bucket
        ).round_trip("p.bin", b"x")
    except ObjectStoreFailure as exc:
        refusals += exc.code == "object_store_outside_boundary"
    wide = ConnectionPolicy(
        name="int",
        allowed_schemes=frozenset({"http"}),
        explicit_private_allowlist=(
            ipaddress.ip_network("127.0.0.0/8"),
            ipaddress.ip_network("::1/128"),
        ),
    )
    for module in (s3_resolver, base_artifact_loading):
        signed = sign_request(
            method="GET",
            endpoint=S3Endpoint("http", "localhost", 8333),
            credentials=creds,
            canonical_uri=f"/{bucket}/model.bin",
        )
        try:
            module._fetch_in_boundary(signed.url, wide, headers=dict(signed.headers))
        except OutboundPolicyError:
            refusals += 1
    check(
        "FTF-H027-P4B-INT",
        "probe and both artifact transports refuse `localhost`, typed",
        refusals == 3,
    )
    check("FTF-H027-P4B-INT", "the refusals opened no connection", len(sockets) == refused_before)
    print(f"routed calls: {len(calls)}; surfaces: {sorted(set(calls))}")
    store.delete_object(bucket, "model.bin")
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4b integration: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print("FTF-H027-P4b integration: all checks passed")


if __name__ == "__main__":
    main()
