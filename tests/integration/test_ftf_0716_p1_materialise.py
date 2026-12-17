#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0716-P1 -- the registered adapter package materialised under an approved serving root, on
real services: the package stored by FTF-0715-P2 in the real SeaweedFS S3 API (SSE-C) and
registered on real PostgreSQL 16 as the restricted `sovra_app` role under row-level security.

  - M1 `materialise_version` (the registry read under the tenant, the real store, SSE-C): the
    copy resolves to the registered digest; one audit event by the training worker;
  - M2 again: the same copy, verified, nothing rewritten;
  - G1 serving approval (`approve_adapter_for_serving` on PostgreSQL, a candidate role assigned):
    without an approved root the factory package is refused; with the root holding its verified
    copy it is approved from that copy; the serving store hands the controller that location;
  - G2 a copy changed on disk after materialising is refused at approval;
  - T3 the app role re-digests the artifact row to the changed copy's digest (it may UPDATE that
    row): materialise and approval both still refuse, bound to the version's digest;
  - T1 another organization's worker cannot materialise this organization's version (row-level
    security: not_a_factory_adapter, nothing written);
  - T2 a stored object changed in the real store after registration is refused on a fresh root
    (the read-side check behind FTF-0715's immutability), nothing written there.

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD and Docker (SeaweedFS).
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0716_p1_materialise.py
"""

from __future__ import annotations

import importlib.util
import secrets
import shutil
import sys
import tempfile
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
p1: Any = reg.p1
s3lab: Any = _load("ftf_0501_direct_upload_s3", HERE / "test_ftf_0501_direct_upload_s3.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.deploy.serving_store_binding import SqlServingStore  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import artifact_reload_inference as ari  # noqa: E402

from app.artifacts.artifact_crud import ActorInfo  # noqa: E402
from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.model_versions.model_role_crud import assign_role  # noqa: E402
from app.model_versions.model_version_crud import ActorInfo as RoleActor  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402
from app.serving.serving_deployment_store import (  # noqa: E402
    ServingDeploymentError,
    approve_adapter_for_serving,
)

CID = "FTF-0716-P1"
FAILURES: list[str] = []
CHECKS = [0]
WORKER = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0716-p1")


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(("ok   " if condition else "FAIL ") + description)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def refusal(action: Any) -> object:
    try:
        action()
    except ari.MaterialiseError as exc:
        return (exc.code, exc.reason)
    except ServingDeploymentError as exc:
        return str(exc)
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
    owner = create_engine(migration_url)
    factory = sessionmaker(
        bind=create_engine(reg._app_role_url(migration_url, app_password)), expire_on_commit=False
    )
    where = reg.scene(owner)
    compiled, job = p1.published_job()
    registered = apr.package_and_register(
        job_directory=job,
        base=p1.base_refs(
            job, trainable_artifact_id=str(where.base_id), weights_digest=reg.BASE_DIGEST
        ),
        training_config_sha256=compiled.training_config_sha256,
        organization_id=where.organization_id,
        project_id=where.project_id,
        storage=store,
        session_factory=factory,
        actor=reg.ACTOR,
    )
    org, project, version = where.organization_id, where.project_id, registered.model_version_id
    root = Path(tempfile.mkdtemp(prefix="ftf0716-root-"))
    other = Path(tempfile.mkdtemp(prefix="ftf0716-other-"))
    try:
        _sections(raw, store, factory, owner, org, project, version, root, other)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(other, ignore_errors=True)
    if FAILURES:
        print(f"{CID} materialise real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} materialise real proof: all {CHECKS[0]} checks passed")


def _sections(
    raw: S3Client,
    store: apr.PackageStorage,
    factory: Any,
    owner: Any,
    org: uuid.UUID,
    project: uuid.UUID,
    version: uuid.UUID,
    root: Path,
    other: Path,
) -> None:
    def materialise(**over: Any) -> ari.MaterialisedAdapter:
        kwargs: dict[str, Any] = {
            "organization_id": org,
            "project_id": project,
            "model_version_id": version,
            "approved_root": root,
            "serving_roots": (root, other),
            "actor": WORKER,
        }
        kwargs.update(over)
        return ari.materialise_version(factory, store, **kwargs)

    done = materialise()
    with owner.connect() as conn:
        digest = conn.execute(
            text("SELECT weights_digest FROM model_versions WHERE id = :v"), {"v": version}
        ).scalar_one()
        audits = conn.execute(
            text(
                "SELECT actor_type, actor_id FROM audit_events WHERE organization_id = :o "
                "AND action = :a AND resource_id = :r"
            ),
            {"o": org, "a": ari.AUDIT_MATERIALISED, "r": str(version)},
        ).all()
    check(
        f"M1 materialised from the real store under the tenant: written, the registered digest "
        f"({done.location})",
        done.written is True
        and done.weights_digest == digest
        and ari.verify_materialised_copy(root.resolve(), done.location, digest)
        and done.location == f"adapter-packages/{org}/{done.location.rsplit('/', 1)[-1]}",
    )
    check(
        f"M1 one audit event by the training worker ({audits})",
        [tuple(a) for a in audits] == [("worker", "training-worker")],
    )
    stamps = {p.name: p.stat().st_mtime_ns for p in (root / done.location).iterdir()}
    again = materialise()
    check(
        "M2 again: the same copy verified, nothing rewritten",
        again.written is False
        and {p.name: p.stat().st_mtime_ns for p in (root / done.location).iterdir()} == stamps,
    )

    context = TenantContext(organization_id=org)
    with tenant_scoped_session_for(factory, context) as session:
        assign_role(
            session,
            context,
            project_id=project,
            model_version_id=version,
            role="candidate",
            idempotency_key="req-0716-p1-role",
            actor=RoleActor("user", "owner", "req-role"),
        )

    def approve(roots: tuple[Path, ...]) -> object:
        with tenant_scoped_session_for(factory, context) as session:
            return approve_adapter_for_serving(
                session, context, project, version, approved_roots=roots
            ).local_source_uri

    check(
        "G1 with no approved root the factory package is not approved (adapter_not_approved)",
        refusal(lambda: approve(())) == "adapter_not_approved",
    )
    check(
        "G1 with the root holding its verified copy it is approved from that copy",
        approve((other, root)) == done.location,
    )
    served = SqlServingStore(
        factory, org, request_id="req-0716-p1-serving", approved_roots=(root,)
    ).approve_adapter(project, version)
    check(
        f"G1 the serving store hands the controller the copy's location ({served.source_uri})",
        served.source_uri == done.location and served.weights_digest == digest,
    )
    (root / done.location / "chat_template.jinja").write_bytes(b"changed on disk")
    check(
        "G2 a copy changed on disk after materialising is refused at approval",
        refusal(lambda: approve((root,))) == "adapter_not_approved",
    )
    # T3 (FTF-0715's certification condition): sovra_app may UPDATE the artifact row, so the
    # changed copy's own digest is written there, as the app role under the tenant. The version
    # row (immutable to that role) is what both checks bind to.
    redigested = f"sha256:{resolve_local_artifact(root, done.location).manifest_sha256}"

    def set_artifact_digest(value: str) -> None:
        with tenant_scoped_session_for(factory, context) as session:
            session.execute(
                text(
                    "UPDATE trainable_artifacts SET weights_digest = :d WHERE id = "
                    "(SELECT trainable_artifact_id FROM model_versions WHERE id = :v)"
                ),
                {"d": value, "v": version},
            )

    set_artifact_digest(redigested)
    try:
        with owner.connect() as conn:
            row_now = conn.execute(
                text(
                    "SELECT a.weights_digest FROM trainable_artifacts a JOIN model_versions v "
                    "ON v.trainable_artifact_id = a.id WHERE v.id = :v"
                ),
                {"v": version},
            ).scalar_one()
        check(
            "T3 the app role re-digested the artifact row to the changed copy's digest",
            row_now == redigested != digest,
        )
        check(
            "T3 materialise refuses the re-digested row against the version's digest",
            refusal(lambda: materialise())
            == ("package_verify_failed", "artifact_row_differs_from_the_version"),
        )
        check(
            "T3 approval refuses the changed copy although the artifact row now matches it",
            refusal(lambda: approve((root,))) == "adapter_not_approved",
        )
    finally:
        set_artifact_digest(digest)

    outsider = reg.scene(owner).organization_id  # a real second organization
    fresh = Path(tempfile.mkdtemp(prefix="ftf0716-t1-"))
    try:
        check(
            "T1 another organization's worker cannot materialise this version (row-level security)",
            refusal(
                lambda: materialise(
                    organization_id=outsider, approved_root=fresh, serving_roots=(fresh,)
                )
            )
            == ("not_a_factory_adapter", "no_factory_adapter_package_version")
            and not any(fresh.iterdir()),
        )
        key = registered_key(store, done.location, org)
        body, _meta = raw.get_object(store.bucket, key, sse_c_headers=store.sse_c_headers())
        raw.put_object(store.bucket, key, body + b" ", sse_c_headers=store.sse_c_headers())
        check(
            "T2 an object changed in the real store after registration is refused on a fresh root, "
            "nothing written there",
            refusal(lambda: materialise(approved_root=fresh, serving_roots=(fresh,)))
            == ("package_verify_failed", "stored_object_differs_from_manifest")
            and not (fresh / done.location).exists(),
        )
    finally:
        shutil.rmtree(fresh, ignore_errors=True)


def registered_key(store: apr.PackageStorage, location: str, org: uuid.UUID) -> str:
    package_id = location.rsplit("/", 1)[-1]
    return f"organizations/{org}/adapter-packages/{package_id}/adapter_config.json"


if __name__ == "__main__":
    main()
