#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0715-P3 -- the final adapter package on the training job's own path, end to end on real
services: `training-job prepare` then `training-job run` through the worker's entry point
(`workers.training.__main__.main`), a real CPU training by the pinned Axolotl, the package stored
in the real SeaweedFS S3 API with SSE-C, and the candidate adapter version registered on real
PostgreSQL 16 as the restricted `sovra_app` role under row-level security.

The world is tests/integration/test_ftf_r003_p5b_prepare_run.py's (`--object-store seaweedfs`:
stored datasets, a locked split manifest, a ready licensed base artifact in a versioned bucket, a
training experiment, a device lease and the real heartbeat store, inside an enforced private
boundary), with the worker configured for packages exactly as deployed: `SOVRA_STORAGE_S3_*`,
`SOVRA_TRAINING_OBJECT_STORE_BUCKET` and its own `SOVRA_ADAPTER_PACKAGE_SSE_C_KEY` (a random key
generated here). The organization already holds a version of the base in the project (the parent
the adapter version records), as a project does before it trains.

  - E1 prepare records the base facts it verified (the artifact row's id, revision, weights digest,
    license and acceptance; the verified base manifest, tokenizer and chat template digests);
  - E2 run: COMPLETED on CPU with the registered candidate version;
  - E3 the version row (factory_trained, adapter, adapter_only, created by the training worker)
    and its private artifact row naming the stored manifest; one register audit event by the
    worker; nothing approved for serving;
  - E4 the stored manifest, read back with the key, is the package of the persisted base facts;
    without the key the object is refused;
  - E5 run again: ALREADY_PUBLISHED with the same version, no new row, no new object;
  - E6 the worker with no package key: BLOCKED adapter_package_storage_unconfigured, nothing
    beaten, no row;
  - F1 (FTF-0715-F1) a second live run whose published `tokenizer.json` is removed after the
    real training and before the package: FAILED artifact_validation_failed, no version row, no
    artifact row, no stored object;
  - X (another organization, with the deployment's own S3 credentials and package key -- the
    worker's, shared by every organization): the object store is NOT the tenant boundary (X1: a
    raw read of organization 1's manifest with that credential and key succeeds). The boundary
    that holds is the application's tenant key policy and PostgreSQL row-level security: X2
    organization 2 cannot read organization 1's package through the reader; X3 it cannot
    register organization 1's package into organization 1's project, X4 nor into its own project
    on organization 1's base (neither is visible to it), each refused before any object is
    written; X5 it sees none of organization 1's rows.

Requires SOVRA_DATABASE_URL (migration-owner role), SOVRA_APP_DB_PASSWORD, Docker (SeaweedFS).
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0715_p3_real_run.py
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import secrets
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p5b = _load("ftf_r003_p5b_live", "tests/integration/test_ftf_r003_p5b_prepare_run.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402
from workers.training import job_packaging as sj  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

from app.model_versions.model_version_schema import ModelVersion  # noqa: E402
from app.services.storage_semantics_client import (  # noqa: E402
    S3Credentials,
    S3Endpoint,
    S3Error,
)

CID = "FTF-0715-P3"


def check(description: str, condition: object) -> None:
    """Recorded with the world's own checks (`p5b.FAILURES`), under this proof's id."""
    p5b.CHECKS[0] += 1
    if not condition:
        p5b.FAILURES.append(f"FAIL [{CID}] {description}")


def _storage(live: Any) -> apr.PackageStorage:
    environ = live.environ
    return apr.PackageStorage(
        endpoint=S3Endpoint(
            scheme=environ["SOVRA_STORAGE_S3_SCHEME"],
            host=environ["SOVRA_STORAGE_S3_HOST"],
            port=int(environ["SOVRA_STORAGE_S3_PORT"]),
            region=environ["SOVRA_STORAGE_S3_REGION"],
        ),
        credentials=S3Credentials(
            access_key=environ["SOVRA_STORAGE_S3_ACCESS_KEY"],
            secret_key=environ["SOVRA_STORAGE_S3_SECRET_KEY"],
        ),
        bucket=environ["SOVRA_TRAINING_OBJECT_STORE_BUCKET"],
        sse_c_key=base64.b64decode(environ["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"]),
    )


def configure_packages(live: Any) -> apr.PackageStorage:
    """The worker's package settings, its own bucket and key, and the project's version of the
    base (the parent the adapter version records)."""
    bucket = f"ftf-0715-p3-{uuid.uuid4().hex[:12]}"
    live.environ["SOVRA_TRAINING_OBJECT_STORE_BUCKET"] = bucket
    live.environ["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"] = base64.b64encode(
        secrets.token_bytes(32)
    ).decode()
    live.real_packager = True
    storage = _storage(live)
    storage.client().create_bucket(bucket)
    artifact = live.env.rows(
        "SELECT id, weights_digest, base_model_revision FROM trainable_artifacts WHERE id = CAST(:a AS uuid)",
        a=str(live.artifact.id),
    )[0]
    with Session(live.env.owner) as session:
        session.add(
            ModelVersion(
                organization_id=live.org,
                project_id=live.project,
                version_number=1,
                import_kind="full_weight",
                origin="imported_weights",
                trainable_artifact_id=artifact.id,
                weights_digest=artifact.weights_digest,
                base_model_revision=artifact.base_model_revision,
                adapter_only=False,
                lineage_completeness="partial",
                created_by="seed",
            )
        )
        session.commit()
    return storage


def counts(live: Any) -> tuple[int, ...]:
    return tuple(
        int(live.env.scalar(sql, o=str(live.org)) or 0)
        for sql in (
            "SELECT count(*) FROM model_versions WHERE organization_id = CAST(:o AS uuid)",
            "SELECT count(*) FROM trainable_artifacts WHERE organization_id = CAST(:o AS uuid)",
            "SELECT count(*) FROM audit_events WHERE organization_id = CAST(:o AS uuid) "
            "AND action LIKE 'adapter_package.%'",
        )
    )


def objects(storage: apr.PackageStorage) -> list[str]:
    listed = storage.client().list_object_versions(storage.bucket)
    return sorted(f"{item.get('key')}@{item.get('version_id')}" for item in listed)


def section_end_to_end(live: Any, storage: apr.PackageStorage) -> None:
    lease, holder = live.lease()
    job = str(uuid.uuid4())
    code, prepared = live.prepare(lease, holder, job)
    check(
        f"E0 prepare: PREPARED ({code} {prepared})",
        code == cli.EXIT_SUPPORTED and prepared.get("status") == "PREPARED",
    )
    if p5b.FAILURES:
        p5b.finish()
    directory, digest = Path(prepared["job_directory"]), prepared["inputs_sha256"]
    facts = cc.load_compiled_inputs(directory, digest).base_facts or {}
    row = live.env.rows(
        "SELECT id::text AS id, base_model_revision, weights_digest, license_id, "
        "license_accepted_by, license_accepted_at FROM trainable_artifacts WHERE id = CAST(:a AS uuid)",
        a=str(live.artifact.id),
    )[0]
    check(
        f"E1 prepare recorded the base facts it verified, the artifact row's and the base files' ({facts})",
        facts.get("trainable_artifact_id") == row.id
        and facts.get("base_model_revision") == row.base_model_revision
        and facts.get("tokenizer_revision") == row.base_model_revision
        and facts.get("weights_digest") == row.weights_digest
        and facts.get("license_id") == row.license_id
        and facts.get("license_acceptance")
        == {
            "accepted_by": str(row.license_accepted_by),
            "accepted_at": row.license_accepted_at.isoformat(),
        }
        and facts.get("base_manifest_sha256") == sv.base_manifest_sha256(directory / "base")
        and fp.base_refs_from_facts(facts).trainable_artifact_id == row.id,
    )
    before = counts(live)
    # F1's job: the same prepared inputs, copied before anything runs on them (prepare is
    # content-addressed, so a second prepare would hand back this very directory, and a job runs
    # only from its own place under the work directory: F1 puts the copy back there).
    live.pristine = (job, directory, digest, live.work / "f1-pristine" / directory.name)
    shutil.copytree(directory, live.pristine[3], symlinks=True)
    code, result = live.run(lease, holder, job, str(directory), digest)
    version = result.get("version") or {}
    live.registered = (version, directory, digest)
    check(
        f"E2 run: COMPLETED on cpu by the real pinned Axolotl, with the registered candidate version ({code} {result})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and (result.get("receipt") or {}).get("device") == "cpu"
        and version.get("created") is True
        and version.get("version_number") == 2
        and str(version.get("manifest_uri", "")).startswith(f"s3://{storage.bucket}/"),
    )
    check(
        f"E2 ...and the run's metrics were written first, unchanged by the package "
        f"(FTF-0711-P1: {result.get('metrics')})",
        (result.get("metrics") or {}).get("status") == "RECORDED",
    )
    if p5b.FAILURES:
        p5b.finish()
    stored_row = live.env.rows(
        "SELECT v.origin, v.import_kind, v.adapter_only, v.created_by, v.weights_digest, "
        "v.trainable_artifact_id::text AS artifact, a.source_type, a.source_uri, a.license_id "
        "FROM model_versions v JOIN trainable_artifacts a ON a.id = v.trainable_artifact_id "
        "WHERE v.id = CAST(:v AS uuid)",
        v=version["model_version_id"],
    )
    got = stored_row[0] if stored_row else None
    check(
        f"E3 the version row is the factory-trained adapter by the training worker, its private artifact row names the stored manifest ({got})",
        got is not None
        and (got.origin, got.import_kind, got.adapter_only, got.created_by)
        == ("factory_trained", "adapter", True, "training-worker")
        and got.weights_digest == version.get("weights_digest")
        and got.artifact == version.get("trainable_artifact_id")
        and got.source_type == "private_s3"
        and got.source_uri == version.get("manifest_uri")
        and got.license_id == row.license_id,
    )
    events = live.env.rows(
        "SELECT actor_type, actor_id FROM audit_events WHERE organization_id = CAST(:o AS uuid) "
        "AND action = :a",
        o=str(live.org),
        a=apr.AUDIT_REGISTERED,
    )
    check(
        f"E3 one register audit event, by the training worker ({events})",
        [(e.actor_type, e.actor_id) for e in events] == [("worker", "training-worker")],
    )
    check(
        "E3 one version row, one artifact row and one audit event were written",
        tuple(a - b for a, b in zip(counts(live), before, strict=True)) == (1, 1, 1),
    )
    roles = live.env.scalar(
        "SELECT count(*) FROM model_role_assignments WHERE model_version_id = CAST(:v AS uuid)",
        v=version["model_version_id"],
    )
    check(f"E3 nothing is approved for serving (roles {roles})", int(roles or 0) == 0)
    manifest = json.loads(
        apr.read_package_manifest(storage, version["manifest_uri"], organization_id=live.org)
    )
    check(
        "E4 the stored manifest, read back with the key, is the package of the persisted base facts",
        manifest["base"]
        == {
            "trainable_artifact_id": facts["trainable_artifact_id"],
            "base_model_revision": facts["base_model_revision"],
            "weights_digest": facts["weights_digest"],
            "base_manifest_sha256": facts["base_manifest_sha256"],
        }
        and manifest["tokenizer"]["revision"] == facts["tokenizer_revision"]
        and [row[::2] for row in manifest["tokenizer"]["files"]] == facts["tokenizer_files"]
        and manifest["chat_template"]["sha256"] == facts["chat_template_sha256"]
        and manifest["license"]["license_id"] == facts["license_id"]
        and manifest["weights_digest"] == version.get("weights_digest"),
    )
    key = str(version["manifest_uri"])[len(f"s3://{storage.bucket}/") :]
    try:
        storage.client().get_object(storage.bucket, key)
        refused = False
    except S3Error:
        refused = True
    check("E4 without the customer key the stored manifest is refused", refused)
    stored = objects(storage)
    after = counts(live)
    code, again = live.run(lease, holder, job, str(directory), digest)
    check(
        f"E5 run again: ALREADY_PUBLISHED with the same version, nothing new ({code} {again})",
        code == cli.EXIT_SUPPORTED
        and again.get("status") == "ALREADY_PUBLISHED"
        and (again.get("version") or {}).get("model_version_id") == version["model_version_id"]
        and (again.get("version") or {}).get("created") is False
        and counts(live) == after
        and objects(storage) == stored,
    )
    saved = live.environ.pop("SOVRA_ADAPTER_PACKAGE_SSE_C_KEY")
    try:
        lease2, holder2 = live.lease()
        code, blocked = live.run(lease2, holder2, job, str(directory), digest)
    finally:
        live.environ["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"] = saved
    check(
        f"E6 no package key: BLOCKED adapter_package_storage_unconfigured, nothing beaten ({code} {blocked})",
        code == cli.EXIT_BLOCKED
        and (blocked.get("status"), blocked.get("code"), blocked.get("reason"))
        == ("BLOCKED", "adapter_package_storage_unconfigured", "package_key_missing")
        and live.beats(lease2.lease_id) == []
        and counts(live) == after,
    )


def section_cross_org(
    live: Any, storage: apr.PackageStorage, version: dict[str, Any], job: Path, digest: str
) -> None:
    from sqlalchemy import text

    from app.artifacts.artifact_crud import ActorInfo
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for

    org1, org2 = live.org, live.env.org2
    uri = str(version["manifest_uri"])
    key = uri[len(f"s3://{storage.bucket}/") :]
    body, _headers = storage.client().get_object(
        storage.bucket, key, sse_c_headers=storage.sse_c_headers()
    )
    check(
        "X1 the store is not the tenant boundary: with the deployment's credential and package key "
        "a raw read of organization 1's manifest succeeds",
        json.loads(body)["base"]["trainable_artifact_id"] == str(live.artifact.id),
    )
    try:
        apr.read_package_manifest(storage, uri, organization_id=org2)
        refused: object = None
    except apr.AdapterRegistrationError as exc:
        refused = (exc.code, exc.reason)
    check(
        f"X2 organization 2 cannot read organization 1's package through the reader ({refused})",
        refused == ("package_invalid", "manifest_uri_is_not_this_organizations_package"),
    )
    facts = cc.load_compiled_inputs(job, digest).base_facts
    config = cc.load_compiled_inputs(job, digest).inputs.training_config_sha256
    own_project = live.env.world("x-org2", org=2).project_id
    actor = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-x")
    for label, project, expected in (
        ("into organization 1's project", live.project, "project_not_found"),
        ("into its own project, on organization 1's base", own_project, "base_unresolved"),
    ):
        stored, rows = objects(storage), counts(live)
        try:
            apr.package_and_register(
                job_directory=job,
                base=fp.base_refs_from_facts(facts),
                training_config_sha256=config,
                organization_id=org2,
                project_id=uuid.UUID(str(project)),
                storage=storage,
                session_factory=live.env.factory,
                actor=actor,
            )
            got: object = None
        except apr.AdapterRegistrationError as exc:
            got = exc.code
        check(
            f"X3/X4 organization 2 packaging organization 1's job {label}: {expected}, nothing "
            f"written to the store, no row for organization 1 ({got})",
            got == expected and objects(storage) == stored and counts(live) == rows,
        )
    with tenant_scoped_session_for(
        live.env.factory, TenantContext(organization_id=org2)
    ) as session:
        seen = [
            int(session.execute(text(sql), {"i": value}).scalar() or 0)
            for sql, value in (
                (
                    "SELECT count(*) FROM model_versions WHERE id = CAST(:i AS uuid)",
                    version["model_version_id"],
                ),
                (
                    "SELECT count(*) FROM trainable_artifacts WHERE id = CAST(:i AS uuid)",
                    version["trainable_artifact_id"],
                ),
                ("SELECT count(*) FROM trainable_artifacts WHERE source_uri = :i", uri),
                (
                    "SELECT count(*) FROM model_versions WHERE organization_id = CAST(:i AS uuid)",
                    str(org1),
                ),
            )
        ]
    check(
        f"X5 under row-level security organization 2 sees none of organization 1's rows ({seen})",
        seen == [0, 0, 0, 0],
    )
    audits = live.env.scalar(
        "SELECT count(*) FROM audit_events WHERE organization_id = CAST(:o AS uuid) "
        "AND action = 'adapter_package.failed'",
        o=str(org2),
    )
    check(
        f"X3/X4 each refusal is organization 2's own audit event ({audits})", int(audits or 0) == 2
    )


def section_removed_tokenizer(live: Any, storage: apr.PackageStorage) -> None:
    """FTF-0715-F1 (a): a live run whose published output loses `tokenizer.json` after the real
    training and before the package ends FAILED artifact_validation_failed, with no version row,
    no artifact row and no stored object."""
    lease, holder = live.lease()
    job, directory, digest, pristine = live.pristine
    directory.rename(directory.with_name(f"{directory.name}-ran"))
    shutil.copytree(pristine, directory, symlinks=True)
    real = cli.ADAPTER_PACKAGER
    removed: list[bool] = []

    class _RemovesTokenizer:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def check(self, job: Any, request: Any) -> None:
            self.inner.check(job, request)

        def package(self, job: Any, request: Any) -> Any:
            target = Path(request.job_directory) / "output" / "tokenizer.json"
            removed.append(target.is_file())
            target.unlink()
            return self.inner.package(job, request)

    def removing(environ: Any) -> Any:
        inner = real(environ)
        return _RemovesTokenizer(inner) if isinstance(inner, sj.StoragePackager) else inner

    before, stored = counts(live), objects(storage)
    cli.ADAPTER_PACKAGER = removing
    try:
        code, result = live.run(lease, holder, job, str(directory), digest)
    finally:
        cli.ADAPTER_PACKAGER = real
    check(
        f"F1 tokenizer.json removed after the real training: FAILED artifact_validation_failed, "
        f"no version row, no artifact row, no object ({code} {result})",
        removed == [True]
        and code == cli.EXIT_BLOCKED
        and (result.get("status"), result.get("code")) == ("FAILED", "artifact_validation_failed")
        and isinstance(result.get("reason"), str)
        and result.get("version") is None
        and counts(live)[:2] == before[:2]
        and objects(storage) == stored,
    )


def main() -> None:
    migration_url = p5b.split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = p5b.split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    done = p5b.split_proof._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if p5b.FAILURES:
        p5b.finish()
    env = p5b.split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = p5b.split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    p5b.split_proof.seed(env)
    live = p5b.Live(env, app_url, "seaweedfs")
    try:
        storage = configure_packages(live)
        live.registered = None
        section_end_to_end(live, storage)
        if live.registered is not None and live.registered[0]:
            section_cross_org(live, storage, *live.registered)
        else:
            check("X the cross-organization section ran on a registered package", False)
        section_removed_tokenizer(live, storage)
    finally:
        shutil.rmtree(live.work, ignore_errors=True)
    if p5b.FAILURES:
        print("\n".join(p5b.FAILURES))
        sys.exit(1)
    print(
        f"{CID} real run: prepare, a real CPU training, package, store and register: "
        f"all {p5b.CHECKS[0]} checks passed"
    )


if __name__ == "__main__":
    main()
