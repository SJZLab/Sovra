#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0715-P2 on the real object store: the adapter package in the SeaweedFS S3 API, and one
whole `package_and_register` against real PostgreSQL and that store.

Run: `uv run --no-sync python3 tests/integration/test_ftf_0715_p2_object_store.py` with
`SOVRA_DATABASE_URL` and `SOVRA_APP_DB_PASSWORD` set, the `axolotl` extra, and the compose `s3`
service reachable (the test boots it with `docker compose up -d s3` when it is not).

What the in-memory stand-in of the task proof assumes is observed here on the real service: an
absent key answers 404, an SSE-C object is not served without its customer key, a written object
reads back byte for byte. The bucket is a fresh one per run on the storage identity the fixture
already has; no identity, policy or bucket setting is added or changed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import secrets
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # helpers only; its suites do not run
    return module


reg: Any = _load("ftf_0715_p2_registration", HERE / "test_ftf_0715_p2_registration.py")
p2: Any = reg.p2
p1: Any = reg.p1
s3lab: Any = _load("ftf_0501_direct_upload_s3", HERE / "test_ftf_0501_direct_upload_s3.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402

from app.services.storage_semantics_client import S3Client, S3Error  # noqa: E402

CID = "FTF-0715-P2"
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    print(("ok   " if condition else "FAIL ") + description)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _status(action: Any) -> object:
    try:
        action()
    except S3Error as exc:
        return exc.status_code
    except apr.AdapterRegistrationError as exc:
        return (exc.code, exc.reason)
    return "ok"


def main() -> None:
    migration_url = reg._required_env("SOVRA_DATABASE_URL")
    app_password = reg._required_env("SOVRA_APP_DB_PASSWORD")
    done = reg._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-train-{uuid.uuid4().hex[:12]}"
    raw = S3Client(endpoint, credentials, timeout_seconds=60.0)
    raw.create_bucket(bucket)
    store = apr.PackageStorage(
        endpoint=endpoint, credentials=credentials, bucket=bucket, sse_c_key=secrets.token_bytes(32)
    )
    headers = store.sse_c_headers()

    compiled, job = p1.published_job()
    config = compiled.training_config_sha256
    org = uuid.uuid4()
    package = fp.build_adapter_package(
        job, job / "output", p1.base_refs(job), training_config_sha256=config
    )
    prefix = f"organizations/{org}/adapter-packages/{uuid.UUID(hex=package.manifest_sha256[:32])}/"
    names = [*fp.PACKAGED_FILES, "manifest.json"]

    check(
        "O1 on the real service an absent key answers 404 (with the customer key presented)",
        _status(lambda: raw.get_object(bucket, prefix + "manifest.json", sse_c_headers=headers))
        == 404,
    )
    stored = apr.store_adapter_package(store, package, organization_id=org)
    check(
        "O2 the six objects are written under the organization's package prefix, the manifest last",
        stored.written == 6
        and [key for key, _s, _h in stored.objects] == [prefix + n for n in names],
    )
    bodies = {
        key: raw.get_object(bucket, key, sse_c_headers=headers)[0] for key, _s, _h in stored.objects
    }
    check(
        "O3 read back from the real store, every object is the package's bytes",
        all(bodies[prefix + f.name] == f.path.read_bytes() for f in package.files)
        and bodies[prefix + "manifest.json"] == package.manifest_bytes
        and all(
            (len(bodies[key]), hashlib.sha256(bodies[key]).hexdigest()) == (size, sha)
            for key, size, sha in stored.objects
        ),
    )
    check(
        "O4 the real store does not serve a package object without its customer key",
        _status(lambda: raw.get_object(bucket, prefix + "adapter_model.safetensors"))
        not in ("ok", 404),
    )
    other_key = dataclasses.replace(store, sse_c_key=secrets.token_bytes(32))
    refused = _status(lambda: apr.store_adapter_package(other_key, package, organization_id=org))
    check(
        f"O5 a writer holding another customer key can neither read nor overwrite "
        f"the package ({refused})",
        refused == ("package_storage_unavailable", "object_store_refused_the_read"),
    )
    again = apr.store_adapter_package(store, package, organization_id=org)
    check(
        "O6 storing the same package again writes nothing",
        again.written == 0 and dataclasses.replace(again, written=6) == stored,
    )
    target = prefix + "tokenizer.json"
    raw.put_object(bucket, target, bodies[target] + b"?", sse_c_headers=headers)
    refused = _status(lambda: apr.store_adapter_package(store, package, organization_id=org))
    check(
        f"O7 a key that holds other bytes is a conflict and is not overwritten ({refused})",
        refused == ("package_conflict", "key_holds_other_bytes")
        and raw.get_object(bucket, target, sse_c_headers=headers)[0] == bodies[target] + b"?",
    )
    raw.put_object(bucket, target, bodies[target], sse_c_headers=headers)
    check(
        "O8 the organization reads its manifest back; another organization is refused",
        apr.read_package_manifest(store, stored.manifest_uri, organization_id=org)
        == package.manifest_bytes
        and _status(
            lambda: apr.read_package_manifest(
                store, stored.manifest_uri, organization_id=uuid.uuid4()
            )
        )
        == ("package_invalid", "manifest_uri_is_not_this_organizations_package"),
    )
    # ---- the whole path: real PostgreSQL and the real store ------------------------------------
    owner = create_engine(migration_url)
    factory = sessionmaker(
        bind=create_engine(reg._app_role_url(migration_url, app_password)), expire_on_commit=False
    )
    where = reg.scene(owner)
    kwargs: dict[str, Any] = {
        "job_directory": job,
        "base": p1.base_refs(
            job, trainable_artifact_id=str(where.base_id), weights_digest=reg.BASE_DIGEST
        ),
        "training_config_sha256": config,
        "organization_id": where.organization_id,
        "project_id": where.project_id,
        "storage": store,
        "session_factory": factory,
        "actor": reg.ACTOR,
    }
    result = apr.package_and_register(**kwargs)
    with owner.connect() as conn:
        row = dict(
            conn.execute(
                text(
                    "SELECT v.origin, v.import_kind, v.adapter_only, "
                    "v.weights_digest, a.source_type, "
                    "a.source_uri, a.status FROM model_versions v JOIN trainable_artifacts a "
                    "ON a.id = v.trainable_artifact_id WHERE v.id = :v"
                ),
                {"v": result.model_version_id},
            )
            .mappings()
            .one()
        )
    manifest = apr.read_package_manifest(
        store, result.manifest_uri, organization_id=where.organization_id
    )
    check(
        "O10 package_and_register on real PostgreSQL and the real store: a factory_trained adapter "
        "version whose artifact row names the stored manifest",
        result.created
        and row
        == {
            "origin": "factory_trained",
            "import_kind": "adapter",
            "adapter_only": True,
            "weights_digest": result.weights_digest,
            "source_type": "private_s3",
            "source_uri": result.manifest_uri,
            "status": "ready",
        }
        and result.manifest_uri.startswith(
            f"s3://{bucket}/organizations/{where.organization_id}/adapter-packages/"
        ),
    )
    document = json.loads(manifest)
    check(
        "O11 the stored manifest is the registered package: its digest is the version's, its files "
        "are in the store with the recorded sha256",
        document["weights_digest"] == result.weights_digest
        and all(
            hashlib.sha256(
                raw.get_object(
                    bucket,
                    result.manifest_uri.split(f"s3://{bucket}/")[1].replace("manifest.json", name),
                    sse_c_headers=headers,
                )[0]
            ).hexdigest()
            == sha
            for name, _size, sha in document["files"]
        ),
    )
    second = apr.package_and_register(**kwargs)
    check(
        "O12 the same job again: the same version, nothing new",
        second == dataclasses.replace(result, created=False),
    )

    if FAILURES:
        print(f"{CID} object store real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} object store real proof: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
