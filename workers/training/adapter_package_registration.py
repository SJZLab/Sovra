"""Final adapter packaging, storing and registering (FTF-0715-P2; FINE_TUNING_FACTORY_RELEASE_1.md
Sections 13-17, 68, 77; AF-09, AF-18).

`package_and_register` takes one finished training publication to a registered candidate:

1. `final_adapter_packaging.build_adapter_package` (FTF-0715-P1) builds and validates the package;
2. `check_registrable` reads, under the tenant's row-level security, that the package can be
   registered at all (before anything is uploaded);
3. `store_adapter_package` writes the five files and then the manifest to private object storage;
4. `register_adapter_version` inserts, in ONE transaction, the adapter's `trainable_artifacts` row
   and its `model_versions` row.

Registering is all it does (Law 13: training having completed authorizes no promotion). It
assigns no role and approves nothing for serving; the artifact row is `private_s3`, which
`approve_adapter_for_serving` refuses until the package is materialised under an approved root
and loaded (FTF-0716). `training-job run` calling this is FTF-0715-P3.

Storage (private, write-once by construction; Section 17):
- key: `organizations/<org>/adapter-packages/<package id>/<file>` (`packages.storage`'s tenant key
  policy), where the package id is the first 128 bits of the package manifest's sha256: the same
  package always has the same keys, a different package never shares one;
- every object is encrypted with the customer key (SSE-C), exactly as
  `workers/evaluation/case_artifact_writer.py` does;
- an object is written only when its key is absent; a key that already holds the same bytes is
  the idempotent case, one that holds other bytes is `package_conflict`; every object written is
  read back and compared; the bytes uploaded are re-hashed against the package first;
- the manifest (`manifest.json`) is written last: a package without it is not a package;
- the rows that pin the digests have no UPDATE (`model_versions`: SELECT and INSERT only), so a
  later change to an object is detected wherever the digest is checked.
  The S3 client has no conditional write, so "absent" is read-then-write: two writers of the same
  package write the same bytes, and two different packages never share a key. Storage-level
  retention (Object Lock) is NOT applied: the storage profile does not qualify it
  (infra/internal/storage-profile.yaml `qualified: false`); follow-up FTF-0715-F1.

Registration (one transaction, a per-project advisory lock, the restricted `sovra_app` role):
- the base artifact is the organization's, `ready`, with the digest and revision the package
  records (`base_unresolved`); its license is accepted now (`license_not_accepted`: an unaccepted
  or revoked license blocks) and is the license the package records;
- the parent is the ONE weights (`full_weight`) model version of the project on that base
  artifact with the same digest and revision: none is `base_unresolved`, more than one is
  `base_ambiguous`; it is never created;
- the artifact row: `private_s3`, the manifest's URI, `weights_digest` = the package's FTF-0304
  digest, the base's `license_id` as inherited lineage, and the organization's existing acceptance
  of that license for the base carried with its original actor and timestamp (no new acceptance
  is created and no license text is written);
- the version row: `adapter`, `factory_trained`, `adapter_only`, the parent, the tokenizer
  revision and chat template digest, lineage `complete`;
- idempotent on the package digest: registering the same package again returns the same rows,
  after checking they are this package's (`package_conflict` otherwise); the same package offered
  for another project is `package_registered_elsewhere`; rows the database refuses (a concurrent
  registration) are `package_conflict`, never an untyped error.

Outcome record (no table of its own; the run state machine is FTF-0801): success is the object
set plus those two rows and the audit event `adapter_package.register`; failure is no row, the
typed `AdapterRegistrationError`, and one audit event `adapter_package.failed` written through
the existing audit-event writer under the tenant. Objects written before a failed transaction
stay as content-addressed leftovers under the package prefix (follow-up FTF-0715-F2: the orphan
sweeper learns that prefix).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from packages.storage.tenant_policy import (
    ObjectKeyPolicyError,
    build_tenant_scoped_object_key,
)
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.artifacts.adapter_package_identity import ADAPTER_PACKAGE_RESOURCE
from app.artifacts.artifact_crud import ActorInfo
from app.artifacts.artifact_schema import TrainableArtifact
from app.artifacts.license_acceptance_workflow import evaluate_license_gate
from app.auth.audit_event_writer import write_audit_event
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.model_versions.model_version_crud import _next_version_number
from app.model_versions.model_version_schema import ModelVersion
from app.projects.project_schema import Project
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint, S3Error
from workers.training.adapters.axolotl_adapter.checkpoint_manifest import manifest_sha256
from workers.training.final_adapter_packaging import (
    PACKAGED_FILES,
    AdapterPackage,
    BaseRefs,
    PackagingError,
    build_adapter_package,
)

__all__ = [
    "AUDIT_FAILED",
    "AUDIT_REGISTERED",
    "MANIFEST_FILE",
    "MAX_OBJECT_BYTES",
    "REGISTRATION_ERROR_CODES",
    "RESOURCE_TYPE",
    "AdapterRegistrationError",
    "PackageStorage",
    "RegisteredAdapter",
    "StoredPackage",
    "check_registrable",
    "package_and_register",
    "record_package_failure",
    "read_package_manifest",
    "register_adapter_version",
    "store_adapter_package",
]

RESOURCE_TYPE: Final = ADAPTER_PACKAGE_RESOURCE
MANIFEST_FILE: Final = "manifest.json"
MAX_OBJECT_BYTES: Final = 1 << 30
AUDIT_REGISTERED: Final = "adapter_package.register"
AUDIT_FAILED: Final = "adapter_package.failed"
REGISTRATION_ERROR_CODES: Final = (
    "artifact_changed_since_publication",
    "base_ambiguous",
    "base_unresolved",
    "license_differs_from_base",
    "license_not_accepted",
    "package_conflict",
    "package_invalid",
    "package_registered_elsewhere",
    "package_storage_unavailable",
    "package_too_large",
    "package_verify_failed",
    "project_not_found",
)
_SSE_C_KEY_BYTES: Final = 32
_BUCKET: Final = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_NOT_FOUND: Final = 404


class AdapterRegistrationError(Exception):
    """The package was not stored or registered (the text is the stable code and reason only)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


def _fail(code: str, reason: str) -> AdapterRegistrationError:
    return AdapterRegistrationError(code, reason)


@dataclass(frozen=True)
class PackageStorage:
    """The private bucket and the customer key every package object is encrypted with."""

    endpoint: S3Endpoint
    credentials: S3Credentials
    bucket: str
    sse_c_key: bytes

    def __post_init__(self) -> None:
        if type(self.sse_c_key) is not bytes or len(self.sse_c_key) != _SSE_C_KEY_BYTES:
            raise ValueError("the SSE-C key must be 32 bytes")
        if type(self.bucket) is not str or not _BUCKET.fullmatch(self.bucket):
            raise ValueError("the bucket name is not a valid bucket name")

    def __repr__(self) -> str:
        return f"PackageStorage(bucket={self.bucket!r})"

    def client(self) -> S3Client:
        return S3Client(self.endpoint, self.credentials, timeout_seconds=60.0)

    def sse_c_headers(self) -> dict[str, str]:
        digest = hashlib.md5(self.sse_c_key, usedforsecurity=False).digest()
        return {
            "x-amz-server-side-encryption-customer-algorithm": "AES256",
            "x-amz-server-side-encryption-customer-key": base64.b64encode(self.sse_c_key).decode(),
            "x-amz-server-side-encryption-customer-key-MD5": base64.b64encode(digest).decode(),
        }


@dataclass(frozen=True)
class StoredPackage:
    package_id: uuid.UUID
    manifest_uri: str
    manifest_sha256: str
    # (key, size, sha256) of every object, the manifest last
    objects: tuple[tuple[str, int, str], ...]
    # how many of them this call wrote (the others were already there with the same bytes)
    written: int


@dataclass(frozen=True)
class RegisteredAdapter:
    model_version_id: uuid.UUID
    trainable_artifact_id: uuid.UUID
    parent_model_version_id: uuid.UUID
    version_number: int
    weights_digest: str
    manifest_uri: str
    created: bool


# -- storage -------------------------------------------------------------------------------------


def _package_id(package: AdapterPackage) -> uuid.UUID:
    return uuid.UUID(hex=package.manifest_sha256[:32])


def _key(organization_id: uuid.UUID, package_id: uuid.UUID, name: str) -> str:
    try:
        return build_tenant_scoped_object_key(organization_id, RESOURCE_TYPE, package_id, name)
    except ObjectKeyPolicyError:
        raise _fail("package_invalid", "object_key_refused_by_tenant_policy") from None


def _write_once(s3: S3Client, storage: PackageStorage, key: str, body: bytes) -> bool:
    """Writes `body` at `key` unless it is already there; True when this call wrote it."""
    headers = storage.sse_c_headers()
    try:
        existing, _meta = s3.get_object(storage.bucket, key, sse_c_headers=headers)
    except S3Error as exc:
        if exc.status_code != _NOT_FOUND:
            raise _fail("package_storage_unavailable", "object_store_refused_the_read") from None
        existing = None
    except OSError:
        raise _fail("package_storage_unavailable", "object_store_unreachable") from None
    if existing is not None:
        if not hmac.compare_digest(existing, body):
            raise _fail("package_conflict", "key_holds_other_bytes")
        return False
    try:
        s3.put_object(storage.bucket, key, body, sse_c_headers=headers)
        stored, _meta = s3.get_object(storage.bucket, key, sse_c_headers=headers)
    except (S3Error, OSError):
        raise _fail("package_storage_unavailable", "object_store_refused_the_write") from None
    if not hmac.compare_digest(stored, body):
        raise _fail("package_verify_failed", "read_back_differs_from_what_was_written")
    return True


def _check_built(package: AdapterPackage) -> None:
    """`package` is as `build_adapter_package` returns it: hash, bytes, digest and files agree."""
    document = dict(package.document)
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    found = (
        manifest_sha256(document),
        document.get("manifest_sha256"),
        canonical,
        document.get("weights_digest"),
        document.get("files"),
        [f.name for f in package.files],
    )
    built = (
        package.manifest_sha256,
        package.manifest_sha256,
        package.manifest_bytes,
        package.weights_digest,
        [[f.name, f.size, f.sha256] for f in package.files],
        list(PACKAGED_FILES),
    )
    if found != built:
        raise _fail("package_invalid", "package_is_not_a_built_package")


def store_adapter_package(
    storage: PackageStorage,
    package: AdapterPackage,
    *,
    organization_id: uuid.UUID,
    client: S3Client | None = None,
) -> StoredPackage:
    """Writes the package's files, then its manifest, under the organization's package prefix (see
    the module docstring). The bytes uploaded are the ones the package hashed."""
    _check_built(package)
    package_id = _package_id(package)
    bodies: list[tuple[str, bytes]] = []
    for item in package.files:
        if item.size > MAX_OBJECT_BYTES:
            raise _fail("package_too_large", "file_exceeds_the_single_object_limit")
        try:
            body = Path(item.path).read_bytes()
        except OSError:
            raise _fail("artifact_changed_since_publication", "packaged_file_unreadable") from None
        if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), item.sha256):
            raise _fail("artifact_changed_since_publication", "packaged_file_changed_before_upload")
        bodies.append((item.name, body))
    bodies.append((MANIFEST_FILE, package.manifest_bytes))
    s3 = client if client is not None else storage.client()
    objects: list[tuple[str, int, str]] = []
    written = 0
    for name, body in bodies:
        key = _key(organization_id, package_id, name)
        written += _write_once(s3, storage, key, body)
        objects.append((key, len(body), hashlib.sha256(body).hexdigest()))
    return StoredPackage(
        package_id=package_id,
        manifest_uri=f"s3://{storage.bucket}/{objects[-1][0]}",
        manifest_sha256=package.manifest_sha256,
        objects=tuple(objects),
        written=written,
    )


def _manifest_key(bucket: str, manifest_uri: object, organization_id: uuid.UUID) -> str | None:
    """The object key `manifest_uri` names, when it is exactly the canonical URI of one of this
    organization's package manifests in `bucket`; None for anything else."""
    prefix = f"s3://{bucket}/"
    if type(manifest_uri) is not str or not manifest_uri.startswith(prefix):
        return None
    key = manifest_uri[len(prefix) :]
    try:
        canonical = build_tenant_scoped_object_key(
            organization_id, RESOURCE_TYPE, uuid.UUID(key.split("/")[3]), MANIFEST_FILE
        )
    except (ObjectKeyPolicyError, ValueError, IndexError):
        return None
    return key if (key,) == (canonical,) else None


def read_package_manifest(
    storage: PackageStorage,
    manifest_uri: str,
    *,
    organization_id: uuid.UUID,
    client: S3Client | None = None,
) -> bytes:
    """The stored manifest of one of THIS organization's packages. A URI outside the bucket or
    outside the organization's package prefix is refused before any storage call."""
    key = _manifest_key(storage.bucket, manifest_uri, organization_id)
    if key is None:
        raise _fail("package_invalid", "manifest_uri_is_not_this_organizations_package")
    s3 = client if client is not None else storage.client()
    try:
        body, _meta = s3.get_object(storage.bucket, key, sse_c_headers=storage.sse_c_headers())
    except (S3Error, OSError):
        raise _fail("package_storage_unavailable", "object_store_refused_the_read") from None
    return body


# -- registration --------------------------------------------------------------------------------


def _resolve(
    session: Session, context: TenantContext, project_id: uuid.UUID, document: Mapping[str, Any]
) -> tuple[TrainableArtifact, ModelVersion]:
    """The base artifact and the one parent version the package names, or a typed refusal."""
    if session.execute(select(Project.id).where(Project.id == project_id)).first() is None:
        raise _fail("project_not_found", "project_is_not_this_organizations")
    base_facts = document["base"]
    base = session.execute(
        select(TrainableArtifact)
        .where(TrainableArtifact.id == uuid.UUID(base_facts["trainable_artifact_id"]))
        .with_for_update(read=True)
    ).scalar_one_or_none()
    if base is None:
        raise _fail("base_unresolved", "base_artifact_not_found")
    if not evaluate_license_gate(base).accepted:
        raise _fail("license_not_accepted", "base_license_not_accepted_or_revoked")
    if base.license_id != document["license"]["license_id"]:
        raise _fail("license_differs_from_base", "package_license_is_not_the_base_artifacts")
    recorded = (base.status, base.weights_digest, base.base_model_revision)
    if recorded != ("ready", base_facts["weights_digest"], base_facts["base_model_revision"]):
        raise _fail("base_unresolved", "base_artifact_changed_since_training")
    parents = (
        session.execute(
            select(ModelVersion).where(
                ModelVersion.project_id == project_id,
                ModelVersion.trainable_artifact_id == base.id,
                ModelVersion.weights_digest == base_facts["weights_digest"],
                ModelVersion.base_model_revision == base_facts["base_model_revision"],
                ModelVersion.import_kind == "full_weight",
            )
        )
        .scalars()
        .all()
    )
    if not parents:
        raise _fail("base_unresolved", "no_model_version_for_the_base")
    if len(parents) != 1:
        raise _fail("base_ambiguous", "more_than_one_model_version_for_the_base")
    return base, parents[0]


def check_registrable(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    package: AdapterPackage,
) -> None:
    """Refuses, before anything is uploaded, a package `register_adapter_version` would refuse."""
    context = TenantContext(organization_id=organization_id)
    with tenant_scoped_session_for(session_factory, context) as session:
        _resolve(session, context, project_id, package.document)


def _registered(
    version: ModelVersion,
    artifact: TrainableArtifact,
    parent_id: uuid.UUID,
    weights_digest: str,
    created: bool,
) -> RegisteredAdapter:
    return RegisteredAdapter(
        model_version_id=version.id,
        trainable_artifact_id=artifact.id,
        parent_model_version_id=parent_id,
        version_number=version.version_number,
        weights_digest=weights_digest,
        manifest_uri=artifact.source_uri,
        created=created,
    )


def register_adapter_version(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    package: AdapterPackage,
    stored: StoredPackage,
    actor: ActorInfo,
) -> RegisteredAdapter:
    """One transaction: the adapter's artifact row and its candidate version row (see the module
    docstring). Idempotent on the package digest."""
    _check_built(package)
    if not isinstance(organization_id, uuid.UUID) or not isinstance(project_id, uuid.UUID):
        raise _fail("package_invalid", "organization_or_project_is_not_a_uuid")
    expected = (
        package.manifest_sha256,
        f"organizations/{organization_id}/{RESOURCE_TYPE}/{_package_id(package)}/{MANIFEST_FILE}",
    )
    if (stored.manifest_sha256, "/".join(str(stored.manifest_uri).split("/")[-5:])) != expected:
        raise _fail("package_invalid", "stored_package_is_not_this_package")
    try:
        return _register(session_factory, organization_id, project_id, package, stored, actor)
    except IntegrityError:
        # a concurrent registration of the same package, or rows the database refuses: no row of
        # this call is left (one transaction), and the caller gets a typed refusal
        raise _fail("package_conflict", "database_refused_the_rows") from None


def _register(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    package: AdapterPackage,
    stored: StoredPackage,
    actor: ActorInfo,
) -> RegisteredAdapter:
    document = package.document
    context = TenantContext(organization_id=organization_id)
    with tenant_scoped_session_for(session_factory, context) as session:
        if session.get_bind().dialect.name.startswith("postgres"):
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"model_versions:{project_id}"},
            )
        base, parent = _resolve(session, context, project_id, document)
        existing = session.execute(
            select(TrainableArtifact).filter_by(source_uri=stored.manifest_uri)
        ).scalar_one_or_none()
        if existing is not None:
            version = session.execute(
                select(ModelVersion).where(
                    ModelVersion.project_id == project_id,
                    ModelVersion.trainable_artifact_id == existing.id,
                )
            ).scalar_one_or_none()
            if version is None:
                raise _fail("package_registered_elsewhere", "package_belongs_to_another_project")
            recorded = (
                existing.source_type,
                existing.weights_digest,
                version.weights_digest,
                version.import_kind,
                version.origin,
                version.adapter_only,
                version.parent_model_version_id,
            )
            digest = package.weights_digest
            mine = ("private_s3", digest, digest, "adapter", "factory_trained", True, parent.id)
            if recorded != mine:
                raise _fail("package_conflict", "rows_at_this_manifest_are_not_this_package")
            return _registered(version, existing, parent.id, digest, False)
        artifact = TrainableArtifact(
            id=uuid.uuid4(),
            organization_id=organization_id,
            display_name=f"adapter-{package.manifest_sha256}",
            source_type="private_s3",
            source_uri=stored.manifest_uri,
            model_family=base.model_family,
            base_model_revision=base.base_model_revision,
            weights_digest=package.weights_digest,
            license_id=base.license_id,
            license_accepted_by=base.license_accepted_by,
            license_accepted_at=base.license_accepted_at,
            trust_remote_code_allowed=False,
            required_python_packages_json=[],
            minimum_gpu_profile_json={},
            status="ready",
        )
        session.add(artifact)
        session.flush()
        version = ModelVersion(
            id=uuid.uuid4(),
            organization_id=organization_id,
            project_id=project_id,
            version_number=_next_version_number(session, context, project_id),
            import_kind="adapter",
            origin="factory_trained",
            trainable_artifact_id=artifact.id,
            weights_digest=package.weights_digest,
            base_model_revision=base.base_model_revision,
            tokenizer_revision=document["tokenizer"]["revision"],
            chat_template_sha256=document["chat_template"]["sha256"],
            serving_config_sha256=None,
            adapter_only=True,
            parent_model_version_id=parent.id,
            lineage_completeness="complete",
            created_by=actor.actor_id,
        )
        session.add(version)
        session.flush()
        write_audit_event(
            session,
            organization_id=organization_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action=AUDIT_REGISTERED,
            resource_type="model_version",
            resource_id=str(version.id),
            request_id=actor.request_id,
            details={
                "project_id": str(project_id),
                "package_manifest_sha256": package.manifest_sha256,
                "weights_digest": package.weights_digest,
                "manifest_uri": stored.manifest_uri,
                "trainable_artifact_id": str(artifact.id),
                "parent_model_version_id": str(parent.id),
                "license_inherited_from_trainable_artifact_id": str(base.id),
                "publication_sha256": document["publication"]["sha256"],
                "checkpoint_manifest_sha256": document["publication"]["checkpoint_manifest_sha256"],
            },
        )
        return _registered(version, artifact, parent.id, package.weights_digest, True)


def record_package_failure(
    session_factory: Callable[[], Session],
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    training_config_sha256: str,
    actor: ActorInfo,
    code: str,
    reason: str,
) -> None:
    with tenant_scoped_session_for(
        session_factory, TenantContext(organization_id=organization_id)
    ) as session:
        write_audit_event(
            session,
            organization_id=organization_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action=AUDIT_FAILED,
            resource_type="training_config",
            resource_id=training_config_sha256,
            request_id=actor.request_id,
            details={"project_id": str(project_id), "failure_code": code, "failure_reason": reason},
        )


def package_and_register(
    *,
    job_directory: Path,
    base: BaseRefs,
    training_config_sha256: str,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    storage: PackageStorage,
    session_factory: Callable[[], Session],
    actor: ActorInfo,
    client: S3Client | None = None,
) -> RegisteredAdapter:
    """Builds, stores and registers the job's adapter package (see the module docstring). A
    refusal at any step leaves no row, is recorded as one `adapter_package.failed` audit event
    and is raised as `AdapterRegistrationError` with the step's own code and reason."""
    try:
        package = build_adapter_package(
            job_directory,
            job_directory / "output",
            base,
            training_config_sha256=training_config_sha256,
        )
        check_registrable(
            session_factory,
            organization_id=organization_id,
            project_id=project_id,
            package=package,
        )
        stored = store_adapter_package(
            storage, package, organization_id=organization_id, client=client
        )
        return register_adapter_version(
            session_factory,
            organization_id=organization_id,
            project_id=project_id,
            package=package,
            stored=stored,
            actor=actor,
        )
    except (PackagingError, AdapterRegistrationError) as exc:
        record_package_failure(
            session_factory,
            organization_id=organization_id,
            project_id=project_id,
            training_config_sha256=training_config_sha256,
            actor=actor,
            code=exc.code,
            reason=exc.reason,
        )
        raise AdapterRegistrationError(exc.code, exc.reason) from None
