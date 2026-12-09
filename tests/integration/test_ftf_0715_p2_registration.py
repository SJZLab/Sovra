#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0715-P2 on real PostgreSQL: the candidate adapter version registered from a package.

Run: `uv run --no-sync python3 tests/integration/test_ftf_0715_p2_registration.py` with
`SOVRA_DATABASE_URL` (the migration owner) and `SOVRA_APP_DB_PASSWORD` set, and the `axolotl`
extra (the publication is written by the real supervisor on a compiled FTF-R003 fixture job).

Every row is written by `workers.training.adapter_package_registration.package_and_register`
as the restricted `sovra_app` role under row-level security. The object store in THIS file is the
in-memory stand-in of tests/tasks/test_ftf_0715_p2.py (this file proves rows, tenant scope, the
license rule, idempotence and the audit record; the real SeaweedFS S3 API is
tests/integration/test_ftf_0715_p2_object_store.py, same CI job).
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[2]
API_ROOT = ROOT / "apps" / "api"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # helpers only; its suites do not run
    return module


p2: Any = _load("ftf_0715_p2_task", ROOT / "tests" / "tasks" / "test_ftf_0715_p2.py")
p1: Any = p2.p1

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402

from app.artifacts.artifact_crud import ActorInfo, revoke_license  # noqa: E402
from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.auth.organization_workspace_schema import (  # noqa: E402
    APP_ROLE_NAME,
    Organization,
    Workspace,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.model_versions.model_role_crud import assign_role, is_validated  # noqa: E402
from app.model_versions.model_version_crud import ActorInfo as RoleActor  # noqa: E402
from app.model_versions.model_version_schema import ModelVersion  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.serving.serving_deployment_store import (  # noqa: E402
    ServingDeploymentError,
    approve_adapter_for_serving,
    approve_for_serving,
)

CID = "FTF-0715-P2"
FAILURES: list[str] = []
CHECKS = [0]
ACTOR = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0715-p2")
REVISION = "v1-04ef3da6"
BASE_DIGEST = "sha256:" + "a" * 64


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    print(("ok   " if condition else "FAIL ") + description)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"BLOCKED_EXTERNAL: {name} is not set -- this proof needs a live Postgres.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _alembic(args: list[str], database_url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": database_url},
        check=False,
    )


@dataclasses.dataclass
class Scene:
    """One organization's project with a ready, licensed base artifact and its base version."""

    organization_id: uuid.UUID
    project_id: uuid.UUID
    base_id: uuid.UUID
    parent_id: uuid.UUID
    accepted_at: datetime


def scene(owner: Any, *, versions: int = 1, status: str = "ready", servable: bool = False) -> Scene:
    """`servable`: the base is a local artifact and its version is one serving can approve once a
    role is assigned (a validated origin), for the revoked-license proof."""
    now = datetime.now(UTC)
    suffix = uuid.uuid4().hex[:10]
    with Session(owner) as session:
        org = Organization(name=f"Org {suffix}", slug=f"org-{suffix}")
        session.add(org)
        session.flush()
        workspace = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(workspace)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=workspace.id,
            name=f"p-{suffix}",
            project_type="agentic_product",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        base = TrainableArtifact(
            organization_id=org.id,
            display_name=f"base-{suffix}",
            source_type="local_filesystem" if servable else "huggingface",
            source_uri=f"bases/{suffix}" if servable else "acme-org/real-base-model",
            model_family="llama",
            base_model_revision=REVISION,
            weights_digest=BASE_DIGEST,
            license_id="apache-2.0",
            license_accepted_by="owner@example.test",
            license_accepted_at=now,
            trust_remote_code_allowed=False,
            required_python_packages_json=[],
            minimum_gpu_profile_json={},
            status=status,
        )
        session.add_all([project, base])
        session.flush()
        parents = [
            ModelVersion(
                organization_id=org.id,
                project_id=project.id,
                version_number=n + 1,
                import_kind="full_weight",
                origin="factory_trained" if servable else "imported_weights",
                trainable_artifact_id=base.id,
                weights_digest=BASE_DIGEST,
                base_model_revision=REVISION,
                adapter_only=False,
                lineage_completeness="partial",
                created_by="seed",
            )
            for n in range(versions)
        ]
        session.add_all(parents)
        session.flush()
        made = Scene(org.id, project.id, base.id, parents[0].id if parents else uuid.uuid4(), now)
        session.commit()
    return made


def sibling_project(owner: Any, where: Scene, *, with_version: bool) -> uuid.UUID:
    """Another project of the same organization, optionally with its own version on the base."""
    with Session(owner) as session:
        workspace = session.execute(
            text("SELECT id FROM workspaces WHERE organization_id = :o"),
            {"o": where.organization_id},
        ).scalar_one()
        project = Project(
            organization_id=where.organization_id,
            workspace_id=workspace,
            name=f"sibling-{uuid.uuid4().hex[:8]}",
            project_type="agentic_product",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        session.add(project)
        session.flush()
        if with_version:
            session.add(
                ModelVersion(
                    organization_id=where.organization_id,
                    project_id=project.id,
                    version_number=1,
                    import_kind="full_weight",
                    origin="imported_weights",
                    trainable_artifact_id=where.base_id,
                    weights_digest=BASE_DIGEST,
                    base_model_revision=REVISION,
                    adapter_only=False,
                    lineage_completeness="partial",
                    created_by="seed",
                )
            )
        made = project.id
        session.commit()
    return uuid.UUID(str(made))


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    done = _alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    heads = _alembic(["heads"], migration_url)
    check(
        f"exactly one head; this slice adds no migration ({heads.stdout.strip()})",
        heads.stdout.count("(head)") == 1,
    )
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    owner = create_engine(migration_url)
    app_engine = create_engine(_app_role_url(migration_url, app_password))
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    check(
        "rows are written by the restricted sovra_app role", app_engine.url.username == "sovra_app"
    )

    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        with owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    def counts(org: uuid.UUID) -> tuple[int, int]:
        return (
            rows("SELECT count(*) AS n FROM trainable_artifacts WHERE organization_id = :o", o=org)[
                0
            ]["n"],
            rows("SELECT count(*) AS n FROM model_versions WHERE organization_id = :o", o=org)[0][
                "n"
            ],
        )

    def audits(org: uuid.UUID, action: str) -> list[dict[str, Any]]:
        return rows(
            "SELECT resource_type, resource_id, actor_type, actor_id, "
            "details_json FROM audit_events "
            "WHERE organization_id = :o AND action = :a ORDER BY created_at",
            o=org,
            a=action,
        )

    compiled, job = p1.published_job()
    config = compiled.training_config_sha256
    store = p2.storage()

    def run(where: Scene, s3: Any, **over: Any) -> apr.RegisteredAdapter:
        kwargs: dict[str, Any] = {
            "job_directory": job,
            "base": p1.base_refs(
                job, trainable_artifact_id=str(where.base_id), weights_digest=BASE_DIGEST
            ),
            "training_config_sha256": config,
            "organization_id": where.organization_id,
            "project_id": where.project_id,
            "storage": store,
            "session_factory": factory,
            "actor": ACTOR,
            "client": s3,
        }
        kwargs.update(over)
        return apr.package_and_register(**kwargs)

    def refused(
        label: str,
        where: Scene,
        code: str,
        reason: str,
        *,
        uploads: int | None = 0,
        s3: Any = None,
        **over: Any,
    ) -> None:
        fake = s3 if s3 is not None else p2.FakeS3()
        before = counts(where.organization_id)
        failed = len(audits(where.organization_id, apr.AUDIT_FAILED))
        try:
            run(where, fake, **over)
        except apr.AdapterRegistrationError as exc:
            check(
                f"{label}: {code}/{reason} (got {exc.code}/{exc.reason})",
                (exc.code, exc.reason) == (code, reason),
            )
        else:
            check(f"{label}: {code}/{reason} (got no refusal)", False)
        check(
            f"{label}: no artifact row and no version row", counts(where.organization_id) == before
        )
        events = audits(where.organization_id, apr.AUDIT_FAILED)
        check(
            f"{label}: one adapter_package.failed audit event with the code, under the tenant",
            len(events) == failed + 1
            and events[-1]["details_json"].get("failure_code") == code
            and events[-1]["details_json"].get("failure_reason") == reason
            and events[-1]["details_json"].get("project_id") == str(where.project_id)
            and (events[-1]["resource_type"], events[-1]["resource_id"])
            == ("training_config", config)
            and (events[-1]["actor_type"], events[-1]["actor_id"]) == ("worker", "training-worker"),
        )
        if uploads is not None:
            check(f"{label}: {uploads} objects in the store", len(fake.objects) == uploads)

    # ---- the candidate version ---------------------------------------------------------------
    one = scene(owner)
    s3 = p2.FakeS3()
    before = counts(one.organization_id)
    result = run(one, s3)
    package = fp.build_adapter_package(
        job,
        job / "output",
        p1.base_refs(job, trainable_artifact_id=str(one.base_id), weights_digest=BASE_DIGEST),
        training_config_sha256=config,
    )
    check(
        "G1 registered: one artifact row and one version row",
        counts(one.organization_id) == (before[0] + 1, before[1] + 1) and result.created,
    )
    artifact = rows(
        "SELECT * FROM trainable_artifacts WHERE id = :i", i=result.trainable_artifact_id
    )[0]
    version = rows("SELECT * FROM model_versions WHERE id = :i", i=result.model_version_id)[0]
    uri = f"s3://{p2.BUCKET}/organizations/{one.organization_id}/adapter-packages/{uuid.UUID(hex=package.manifest_sha256[:32])}/manifest.json"
    check(
        "G2 the artifact row: private_s3, the stored manifest's URI, the "
        "package's FTF-0304 digest, ready",
        (
            artifact["source_type"],
            artifact["source_uri"],
            artifact["weights_digest"],
            artifact["status"],
        )
        == ("private_s3", uri, package.weights_digest, "ready")
        and artifact["base_model_revision"] == REVISION
        and artifact["model_family"] == "llama"
        and artifact["display_name"] == f"adapter-{package.manifest_sha256}"
        and artifact["trust_remote_code_allowed"] is False
        and result.manifest_uri == uri,
    )
    check(
        "G3 the license is the base's, and its acceptance is the base's own "
        "(same actor and timestamp)",
        artifact["license_id"] == "apache-2.0"
        and artifact["license_accepted_by"] == "owner@example.test"
        and artifact["license_accepted_at"]
        == rows(
            "SELECT license_accepted_at AS t FROM trainable_artifacts WHERE id = :i", i=one.base_id
        )[0]["t"],
    )
    check(
        "G4 the version row: adapter, factory_trained, adapter-only, the one "
        "parent, lineage complete",
        (
            version["import_kind"],
            version["origin"],
            version["adapter_only"],
            version["lineage_completeness"],
        )
        == ("adapter", "factory_trained", True, "complete")
        and version["parent_model_version_id"] == one.parent_id == result.parent_model_version_id
        and version["trainable_artifact_id"] == result.trainable_artifact_id
        and version["project_id"] == one.project_id
        and version["organization_id"] == one.organization_id,
    )
    check(
        "G5 ...with the package's digest, the base revision, tokenizer revision "
        "and template digest",
        version["weights_digest"] == package.weights_digest == result.weights_digest
        and version["base_model_revision"] == REVISION
        and version["tokenizer_revision"] == REVISION
        and version["chat_template_sha256"] == package.document["chat_template"]["sha256"]
        and version["serving_config_sha256"] is None
        and version["endpoint_reference"] is None
        and version["created_by"] == "training-worker"
        and version["version_number"] == 2 == result.version_number,
    )
    events = audits(one.organization_id, apr.AUDIT_REGISTERED)
    check(
        "G6 one adapter_package.register audit event names the version, package, "
        "parent and license source",
        len(events) == 1
        and (events[0]["resource_type"], events[0]["resource_id"])
        == ("model_version", str(result.model_version_id))
        and events[0]["details_json"]
        == {
            "project_id": str(one.project_id),
            "package_manifest_sha256": package.manifest_sha256,
            "weights_digest": package.weights_digest,
            "manifest_uri": uri,
            "trainable_artifact_id": str(result.trainable_artifact_id),
            "parent_model_version_id": str(one.parent_id),
            "license_inherited_from_trainable_artifact_id": str(one.base_id),
            "publication_sha256": package.document["publication"]["sha256"],
            "checkpoint_manifest_sha256": package.document["publication"][
                "checkpoint_manifest_sha256"
            ],
        }
        and audits(one.organization_id, apr.AUDIT_FAILED) == [],
    )
    check(
        "G7 the stored manifest is the package's, and the six objects are in the store",
        apr.read_package_manifest(store, uri, organization_id=one.organization_id, client=s3)
        == package.manifest_bytes
        and len(s3.objects) == 6,
    )
    puts = len([c for c in s3.calls if c[0] == "PUT"])
    again = run(one, s3)
    check(
        "G8 registering the same package again: the same rows, nothing new written anywhere",
        again == dataclasses.replace(result, created=False)
        and counts(one.organization_id) == (before[0] + 1, before[1] + 1)
        and len([c for c in s3.calls if c[0] == "PUT"]) == puts
        and len(audits(one.organization_id, apr.AUDIT_REGISTERED)) == 1,
    )

    # ---- Law 13: registered, not approved ------------------------------------------------------
    context = TenantContext(organization_id=one.organization_id)
    check(
        "L1 no role is assigned to the new version",
        rows(
            "SELECT count(*) AS n FROM model_role_assignments WHERE model_version_id = :v",
            v=result.model_version_id,
        )[0]["n"]
        == 0,
    )
    with tenant_scoped_session_for(factory, context) as session:
        row = session.get(ModelVersion, result.model_version_id)
        validated = row is not None and is_validated(session, context, row)
        try:
            approve_adapter_for_serving(session, context, one.project_id, result.model_version_id)
            code = "approved"
        except ServingDeploymentError as exc:
            code = exc.code
    check(
        f"L2 the serving gate does not approve the packaged adapter (got {code})",
        code == "adapter_not_approved",
    )
    check(
        "L2b ...although a factory_trained version counts as validated: "
        "packaging alone never serves",
        validated,
    )

    # ---- tenant scope --------------------------------------------------------------------------
    two = scene(owner)
    with tenant_scoped_session_for(
        factory, TenantContext(organization_id=two.organization_id)
    ) as session:
        seen = (
            session.execute(
                text("SELECT count(*) FROM model_versions WHERE id = :v"),
                {"v": result.model_version_id},
            ).scalar_one(),
            session.execute(
                text("SELECT count(*) FROM trainable_artifacts WHERE id = :a"),
                {"a": result.trainable_artifact_id},
            ).scalar_one(),
            session.execute(
                text("SELECT count(*) FROM audit_events WHERE action = :a AND resource_id = :r"),
                {"a": apr.AUDIT_REGISTERED, "r": str(result.model_version_id)},
            ).scalar_one(),
        )
    check("T1 another organization reads neither row nor the audit event (RLS)", seen == (0, 0, 0))
    refused(
        "T2 another organization registering against this organization's base artifact",
        dataclasses.replace(two, base_id=one.base_id),
        "base_unresolved",
        "base_artifact_not_found",
    )
    refused(
        "T3 another organization naming this organization's project",
        dataclasses.replace(two, project_id=one.project_id),
        "project_not_found",
        "project_is_not_this_organizations",
    )
    check(
        "T3b ...and nothing of it reached this organization",
        counts(one.organization_id) == (before[0] + 1, before[1] + 1)
        and audits(one.organization_id, apr.AUDIT_FAILED) == [],
    )
    try:
        apr.read_package_manifest(store, uri, organization_id=two.organization_id, client=s3)
        code = "read"
    except apr.AdapterRegistrationError as exc:
        code = exc.code
    check(
        f"T4 another organization cannot read the stored manifest (got {code})",
        code == "package_invalid",
    )
    try:
        with tenant_scoped_session_for(factory, context) as session:
            session.execute(
                text("UPDATE model_versions SET weights_digest = :d WHERE id = :v"),
                {"d": "sha256:" + "0" * 64, "v": result.model_version_id},
            )
        code = "updated"
    except DBAPIError as exc:
        code = type(exc.orig).__name__
    check(
        f"T5 the app role cannot change the registered version's digest afterwards (got {code})",
        code == "InsufficientPrivilege",
    )
    with tenant_scoped_session_for(
        factory, TenantContext(organization_id=two.organization_id)
    ) as session:
        try:
            session.add(
                ModelVersion(
                    organization_id=one.organization_id,
                    project_id=one.project_id,
                    version_number=99,
                    import_kind="adapter",
                    origin="factory_trained",
                    trainable_artifact_id=result.trainable_artifact_id,
                    weights_digest=package.weights_digest,
                    base_model_revision=REVISION,
                    adapter_only=True,
                    parent_model_version_id=one.parent_id,
                    created_by="other",
                )
            )
            session.flush()
            code = "inserted"
        except DBAPIError as exc:
            code = type(exc.orig).__name__
            session.rollback()
    check(
        f"T6 another organization cannot insert a version into this organization (got {code})",
        code == "InsufficientPrivilege",
    )

    # ---- refusals: no row, one audit event -----------------------------------------------------
    refused(
        "N1 a project with no model version for the base",
        scene(owner, versions=0),
        "base_unresolved",
        "no_model_version_for_the_base",
    )
    refused(
        "N2 a project with two model versions for the base",
        scene(owner, versions=2),
        "base_ambiguous",
        "more_than_one_model_version_for_the_base",
    )
    refused(
        "N3 a base artifact that is not ready",
        scene(owner, status="registered"),
        "base_unresolved",
        "base_artifact_changed_since_training",
    )
    three = scene(owner)
    refused(
        "N4 a base artifact whose digest is not the one trained on",
        three,
        "base_unresolved",
        "base_artifact_changed_since_training",
        base=p1.base_refs(
            job, trainable_artifact_id=str(three.base_id), weights_digest="sha256:" + "b" * 64
        ),
    )
    refused(
        "N4b a base artifact whose revision is not the one trained on",
        three,
        "base_unresolved",
        "base_artifact_changed_since_training",
        base=p1.base_refs(
            job,
            trainable_artifact_id=str(three.base_id),
            weights_digest=BASE_DIGEST,
            base_model_revision="v2",
            tokenizer_revision="v2",
        ),
    )
    refused(
        "N5 a package whose license is not the base artifact's",
        three,
        "license_differs_from_base",
        "package_license_is_not_the_base_artifacts",
        base=p1.base_refs(
            job,
            trainable_artifact_id=str(three.base_id),
            weights_digest=BASE_DIGEST,
            license_id="mit",
        ),
    )
    refused(
        "N6 a base artifact id that does not exist",
        three,
        "base_unresolved",
        "base_artifact_not_found",
        base=p1.base_refs(job, trainable_artifact_id=str(uuid.uuid4()), weights_digest=BASE_DIGEST),
    )
    refused(
        "N7 an unresolved base revision (the package itself is refused)",
        three,
        "base_unresolved",
        "base_revision_not_pinned",
        base=p1.base_refs(
            job,
            trainable_artifact_id=str(three.base_id),
            weights_digest=BASE_DIGEST,
            base_model_revision="main",
            tokenizer_revision="main",
        ),
    )
    tokenizer = job / "output" / "tokenizer.json"
    content = tokenizer.read_bytes()
    tokenizer.unlink()
    refused("N8 an absent packaged file", three, "artifact_file_missing", "required_file_absent")
    tokenizer.write_bytes(content)
    failing = p2.FakeS3()
    failing.fail = "put"
    refused(
        "N9 an object store that refuses the write",
        three,
        "package_storage_unavailable",
        "object_store_refused_the_write",
        s3=failing,
    )

    # The parent is the PROJECT's: a sibling project's version on the same base is not one.
    seven = scene(owner)
    lonely = sibling_project(owner, seven, with_version=False)
    refused(
        "N12 a project with no version of its own, while a sibling project has one on that base",
        dataclasses.replace(seven, project_id=lonely),
        "base_unresolved",
        "no_model_version_for_the_base",
    )
    first = run(seven, p2.FakeS3())
    other = sibling_project(owner, seven, with_version=True)
    refused(
        "N13 the same package offered for another project of the organization",
        dataclasses.replace(seven, project_id=other),
        "package_registered_elsewhere",
        "package_belongs_to_another_project",
        uploads=6,
    )
    check(
        "N13b ...and the project that registered it still gets its own version back",
        run(seven, p2.FakeS3()) == dataclasses.replace(first, created=False),
    )
    # A row the database's own constraint refuses (here: the artifact name already taken, as a
    # concurrent registration of the same package from another project would leave it).
    eight = scene(owner)
    name = (
        "adapter-"
        + fp.build_adapter_package(
            job,
            job / "output",
            p1.base_refs(job, trainable_artifact_id=str(eight.base_id), weights_digest=BASE_DIGEST),
            training_config_sha256=config,
        ).manifest_sha256
    )
    with Session(owner) as session:
        session.add(
            TrainableArtifact(
                organization_id=eight.organization_id,
                display_name=name,
                source_type="huggingface",
                source_uri="acme-org/another",
                model_family="llama",
                base_model_revision=REVISION,
                license_id="apache-2.0",
                trust_remote_code_allowed=False,
                required_python_packages_json=[],
                minimum_gpu_profile_json={},
                status="registered",
            )
        )
        session.commit()
    refused(
        "N14 rows the database refuses (unique artifact name) are a typed "
        "refusal, never a raw error",
        eight,
        "package_conflict",
        "database_refused_the_rows",
        uploads=6,
    )

    # The license: revoked before packaging, and revoked between the upload and the transaction.
    four = scene(owner)
    with tenant_scoped_session_for(
        factory, TenantContext(organization_id=four.organization_id)
    ) as session:
        revoke_license(
            session,
            TenantContext(organization_id=four.organization_id),
            four.base_id,
            actor=ActorInfo("user", "owner", "req-revoke"),
        )
    refused(
        "N10 a base license revoked before packaging",
        four,
        "license_not_accepted",
        "base_license_not_accepted_or_revoked",
    )
    five = scene(owner)

    class RevokingS3(p2.FakeS3):
        """Revokes the base license when the manifest (the last object) is written."""

        def put_object(self, bucket: str, key: str, body: bytes, **more: Any) -> dict[str, str]:
            if key.endswith("/manifest.json"):
                ctx = TenantContext(organization_id=five.organization_id)
                with tenant_scoped_session_for(factory, ctx) as session:
                    revoke_license(
                        session, ctx, five.base_id, actor=ActorInfo("user", "owner", "req-revoke")
                    )
            return super().put_object(bucket, key, body, **more)

    refused(
        "N11 a base license revoked after the upload, before the transaction",
        five,
        "license_not_accepted",
        "base_license_not_accepted_or_revoked",
        uploads=6,
        s3=RevokingS3(),
    )
    print(
        "     (N11: the six objects stay as content-addressed leftovers under "
        "the package prefix; no row names them)"
    )

    # ---- a base license revoked AFTER packaging still blocks serving ---------------------------
    # A base serving approves today (local artifact, validated version, an active role), an
    # adapter packaged on it, and a hand-seeded local twin of that adapter with a role: the twin
    # stands for the package once FTF-0716 has materialised it, so the adapter gate can be asked.
    six = scene(owner, servable=True)
    packaged = run(six, p2.FakeS3())
    ctx6 = TenantContext(organization_id=six.organization_id)
    with Session(owner) as session:
        twin_artifact = TrainableArtifact(
            organization_id=six.organization_id,
            display_name=f"twin-{uuid.uuid4().hex[:8]}",
            source_type="local_filesystem",
            source_uri=f"adapters/{uuid.uuid4().hex[:8]}",
            model_family="llama",
            base_model_revision=REVISION,
            weights_digest=packaged.weights_digest,
            license_id="apache-2.0",
            license_accepted_by="owner@example.test",
            license_accepted_at=six.accepted_at,
            trust_remote_code_allowed=False,
            required_python_packages_json=[],
            minimum_gpu_profile_json={},
            status="ready",
        )
        session.add(twin_artifact)
        session.flush()
        twin = ModelVersion(
            organization_id=six.organization_id,
            project_id=six.project_id,
            version_number=50,
            import_kind="adapter",
            origin="factory_trained",
            trainable_artifact_id=twin_artifact.id,
            weights_digest=packaged.weights_digest,
            base_model_revision=REVISION,
            adapter_only=True,
            parent_model_version_id=six.parent_id,
            lineage_completeness="complete",
            created_by="seed",
        )
        session.add(twin)
        session.flush()
        twin_id = twin.id
        session.commit()
    with tenant_scoped_session_for(factory, ctx6) as session:
        for n, target in enumerate((six.parent_id, twin_id, packaged.model_version_id)):
            assign_role(
                session,
                ctx6,
                project_id=six.project_id,
                model_version_id=target,
                role="candidate",
                idempotency_key=f"req-0715-role-{n}",
                actor=RoleActor("user", "owner", "req-role"),
            )

    def gates() -> dict[str, str]:
        outcome = {}
        for name, gate, target in (
            ("base", approve_for_serving, six.parent_id),
            ("materialised twin", approve_adapter_for_serving, twin_id),
            ("packaged adapter", approve_adapter_for_serving, packaged.model_version_id),
        ):
            with tenant_scoped_session_for(factory, ctx6) as session:
                try:
                    gate(session, ctx6, six.project_id, target)
                    outcome[name] = "approved"
                except ServingDeploymentError as exc:
                    outcome[name] = exc.code
        return outcome

    before_revoke = gates()
    check(
        f"R1 before any revocation serving approves the base and the materialised "
        f"twin ({before_revoke})",
        before_revoke["base"] == "approved" and before_revoke["materialised twin"] == "approved",
    )
    check(
        "R1b ...and still not the packaged adapter, even with a role: it is "
        "private_s3 until FTF-0716",
        before_revoke["packaged adapter"] == "adapter_not_approved",
    )
    with tenant_scoped_session_for(factory, ctx6) as session:
        revoke_license(session, ctx6, six.base_id, actor=ActorInfo("user", "owner", "req-revoke"))
    after_revoke = gates()
    check(
        f"R2 after the base license is revoked, serving no longer approves the "
        f"base ({after_revoke})",
        after_revoke["base"] in ("artifact_not_usable", "license_not_accepted"),
    )
    print(
        "     OBSERVED (reported, not asserted): with the base license revoked, the adapter gate "
        f"alone answers {after_revoke['materialised twin']!r} for the "
        f"materialised twin; an adapter "
        "is served only on a base deployment the controller approves in the same call"
    )
    check(
        "R3 the adapter's own rows are untouched by the revocation (history is not rewritten)",
        rows(
            "SELECT status, license_accepted_by FROM trainable_artifacts WHERE id = :i",
            i=packaged.trainable_artifact_id,
        )[0]
        == {"status": "ready", "license_accepted_by": "owner@example.test"},
    )
    refused(
        "R4 packaging the same job again after the revocation",
        six,
        "license_not_accepted",
        "base_license_not_accepted_or_revoked",
    )

    if FAILURES:
        print(f"{CID} registration real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} registration real proof: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
