#!/usr/bin/env python3
"""FTF-H027-P4c-1 -- base artifact loading through the declared boundary at its entry points.

Runs in the storage-semantics-integration job after the P4b step, against the same live
SeaweedFS fixture (booted here when it is not answering), with SOVRA_PRIVATE_BOUNDARY set to
the committed infra/policies/private_data_plane.yaml (object store 127.0.0.1:8333 declared on
data, training and registry). The P4b proof called the transports directly; this one goes in
through the real entry points, with their default transports:

  1. routed: a real base artifact is published (FTF-0706's live builder), its approved digest
     computed by FTF-0306 on the `registry` surface, then `prepare_training_job` and
     `load_base_artifact` load it on the `training` surface -- every connection through the
     boundary, the job's datasets mounted only after the verified base files exist;
  2. refused: the same store under the undeclared `localhost` spelling is the coded
     `artifact_location_denied` refusal (state failed), with no socket opened, no dataset
     mounted and no job directory left.

`open_boundary_stream` and the boundary's socket stage are wrapped with counters, so routing
is measured, not assumed. A missing variable or an unreachable fixture FAILS this script.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import packages.security.privacy_boundary as pb  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402

from app.services.storage_semantics_client import S3Client, S3Endpoint  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-H027-P4C1-INT"


def check(description: str, condition: bool) -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _live_module() -> Any:
    path = ROOT / "tests" / "integration" / "test_ftf_0706_base_artifact_loading_s3.py"
    spec = importlib.util.spec_from_file_location("ftf0706_live", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    print("FTF-H027-P4c-1 entry points: SeaweedFS never answered -- FAILING, not skipping")
    sys.exit(1)


def main() -> int:
    logging.disable(logging.CRITICAL)
    if not os.environ.get("SOVRA_PRIVATE_BOUNDARY"):
        print("FTF-H027-P4c-1 entry points: SOVRA_PRIVATE_BOUNDARY unset -- FAILING, not skipping")
        return 1
    _ensure_fixture()
    boundary = pb.runtime_private_boundary()
    check(
        "the committed boundary is the process boundary",
        boundary is not None and boundary.boundary_id == "sovra-local-stack",
    )
    live_mod = _live_module()
    fx = live_mod.fx
    _, credentials = live_mod._endpoint_and_credentials()
    declared = S3Endpoint("http", "127.0.0.1", 8333)
    live = live_mod.Live(S3Client(declared, credentials), declared, credentials)

    surfaces: list[str] = []
    sockets: list[str] = []
    real_stream = pb.open_boundary_stream
    real_socket = pb._open

    def counting_stream(*args: Any, **kwargs: Any) -> Any:
        surfaces.append(str(args[1]))
        return real_stream(*args, **kwargs)

    def counting_socket(url: str, endpoint: Any, *args: Any, **kwargs: Any) -> Any:
        sockets.append(endpoint.name)
        return real_socket(url, endpoint, *args, **kwargs)

    pb.open_boundary_stream = counting_stream
    pb._open = counting_socket

    before = len(surfaces)
    bucket, _prefix, artifact, _versions = live.publish(fx.base_files())
    check(
        "publishing uploads on data and computes the approved digest on registry, nothing else",
        "registry" in surfaces[before:] and set(surfaces[before:]) == {"data", "registry"},
    )

    before = len(surfaces)
    out = live.prepare(bucket, artifact)
    check(
        f"prepare_training_job loads the approved artifact ({getattr(out.error, 'code', None)})",
        out.error is None and out.prepared is not None,
    )
    check(
        "datasets were mounted after the verified base files existed",
        out.mount_calls == [{"base_tokenizer_present": True, "base_weights_present": True}],
    )
    check(
        "every prepare_training_job fetch went through the boundary on training",
        len(surfaces) > before and set(surfaces[before:]) == {"training"},
    )

    config = fx.make_config(
        str(artifact.id), artifact.weights_digest[7:], artifact.base_model_revision
    )
    before = len(surfaces)
    target = Path(tempfile.mkdtemp(prefix="p4c1-load-")) / "base"
    loaded = bal.load_base_artifact(
        config, artifact, connection=live.connection(bucket), directory=target, policy=live.policy
    )
    check(
        "load_base_artifact loads it through the boundary on training",
        (target / "tokenizer.json").is_file()
        and loaded is not None
        and len(surfaces) > before
        and set(surfaces[before:]) == {"training"},
    )

    undeclared = S3Endpoint("http", "localhost", 8333)
    refused_connection = live_mod.PrivateS3ConnectionConfig(
        endpoint=undeclared,
        credentials=credentials,
        expected_bucket=bucket,
        tenant_key_prefix=live_mod.TENANT,
    )
    sockets_before = len(sockets)
    out = live.prepare(bucket, artifact, connection=refused_connection)
    check(
        "prepare_training_job against the undeclared spelling is artifact_location_denied (failed)",
        out.error is not None
        and out.error.code == "artifact_location_denied"
        and out.error.state == bal.STATE_FAILED,
    )
    check("the refused job mounted no dataset", out.mount_calls == [])
    check("the refused job left no job directory", out.job_dir_exists_after is False)
    refused_target = Path(tempfile.mkdtemp(prefix="p4c1-refused-")) / "base"
    code = None
    try:
        bal.load_base_artifact(
            config,
            artifact,
            connection=refused_connection,
            directory=refused_target,
            policy=live.policy,
        )
    except bal.BaseArtifactLoadError as exc:
        code = (exc.code, exc.state)
    check(
        "load_base_artifact against the undeclared spelling is artifact_location_denied (failed)",
        code == ("artifact_location_denied", bal.STATE_FAILED) and not refused_target.exists(),
    )
    check("the refusals opened no connection", len(sockets) == sockets_before)
    print(f"routed surfaces: {sorted(set(surfaces))}; sockets opened: {len(sockets)}")
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-1 entry points: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-1 entry points: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
