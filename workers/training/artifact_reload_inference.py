"""The final adapter reloaded for inference (FTF-0716; FINE_TUNING_FACTORY_RELEASE_1.md Sections
13-17, 68, 77; CAP-09). Slice P1: the stored package materialised under an approved serving root.

The packet names `services/training-worker/trainers/artifact_reload_inference_test.py`; the code
lives in `workers/training/` as every training-worker module does, and is not named `*_test.py`
(the gates read such a file as a test, so its code would never be judged).

`materialise_adapter_package` copies one registered adapter package (FTF-0715-P2) from private
object storage to `<approved root>/adapter-packages/<organization>/<package id>`
(`adapter_package_identity.materialised_location`), the only place `approve_adapter_for_serving`
looks for it:

1. the manifest is read through the package reader (`read_package_manifest`: the organization's
   own package prefix only, SSE-C); it must be an `ftf.adapter_package.v1` document stored as
   exactly its canonical bytes, whose own hash is its `manifest_sha256`, whose package id (the
   first 128 bits of that hash) is the one its key names, and whose `weights_digest` is the
   registered version's;
2. every file the manifest lists (exactly the five packaged files) is read back and must have
   the size and sha256 the manifest records. This read-side check is what makes the stored
   package effectively immutable (FTF-0715's condition): an object changed in storage after
   registration is refused here, before anything is served;
3. before anything is read from storage, every level between the root and the destination is
   made one at a time and must be a plain directory (`lstat`: never a symlink or a file), so no
   write can leave the root. The files are written to a fresh directory beside the destination
   (0o640, each file and the directory fsynced) and moved into place with one atomic rename; a
   rename that fails with no copy at the destination is `approved_root_unusable` (never reported
   materialised), and a failed write (disk full) is typed too. A destination that already
   exists is never overwritten: it is verified, and reused when it is exactly this package
   (`written` false), refused otherwise (`materialised_copy_differs`). Two materialisations of
   the same version race only on the rename: one wins, the other verifies the winner's copy and
   removes its own; no partial tree is ever at the destination;
4. the copy is verified the way serving verifies it: `resolve_local_artifact` (FTF-0304) must
   give the registered `weights_digest`, else the copy is removed (`package_verify_failed`).

Every refusal is a typed `MaterialiseError` (`code`, `reason`); nothing is left half-written.

`materialise_version` is the worker's entry (`training-job materialise`): it reads the version and
its artifact as the restricted app role under the tenant's row-level security (an adapter,
factory-trained, whose artifact is a `private_s3` package: anything else is `not_a_factory_adapter`
-- one answer for a version that does not exist, is another tenant's or is not a package). The
digest every check binds to is the version's `weights_digest` (`model_versions` rows are immutable
to the app role); an artifact row whose digest differs from it (sovra_app may UPDATE that row, say
re-digested to match a changed copy) is `package_verify_failed`, before anything is read. It takes
the approved root it is given only when it is one of the serving roots, refuses when a copy of the
package already sits under ANOTHER serving root (`materialised_copy_ambiguous`: approval needs
exactly one), and records the outcome as one content-free audit event (`adapter_package.materialise`
or `adapter_package.materialise_failed`) by the training worker. A refusal stands even when the
database will not take its audit event; a success whose audit event is not written is
`registry_unavailable` (the verified copy stays and a re-run reuses it).
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.artifacts.adapter_package_identity import is_adapter_package, materialised_location
from app.artifacts.artifact_crud import ActorInfo, ArtifactNotFoundError, get_artifact
from app.artifacts.local_artifact_resolver import (
    LocalArtifactResolutionError,
    resolve_local_artifact,
)
from app.auth.audit_event_writer import write_audit_event
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.model_versions.model_version_crud import ModelVersionNotFoundError, get_model_version
from app.services.storage_semantics_client import S3Client, S3Error
from workers.training.adapter_package_registration import (
    MANIFEST_FILE,
    AdapterRegistrationError,
    PackageStorage,
    read_package_manifest,
)
from workers.training.adapters.axolotl_adapter.checkpoint_manifest import manifest_sha256
from workers.training.final_adapter_packaging import PACKAGE_SCHEMA, PACKAGED_FILES

__all__ = [
    "AUDIT_MATERIALISED",
    "AUDIT_MATERIALISE_FAILED",
    "MATERIALISE_ERROR_CODES",
    "MaterialiseError",
    "MaterialisedAdapter",
    "materialise_adapter_package",
    "materialise_version",
    "verify_materialised_copy",
]

MATERIALISE_ERROR_CODES: Final = (
    "approved_root_not_a_serving_root",
    "approved_root_unusable",
    "materialised_copy_ambiguous",
    "materialised_copy_differs",
    "not_a_factory_adapter",
    "package_invalid",
    "package_storage_unavailable",
    "package_verify_failed",
    "registry_unavailable",
)
_FILE_MODE: Final = 0o640
AUDIT_MATERIALISED: Final = "adapter_package.materialise"
AUDIT_MATERIALISE_FAILED: Final = "adapter_package.materialise_failed"


class MaterialiseError(Exception):
    """The package was not materialised (the text is the stable code and reason only)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class MaterialisedAdapter:
    approved_root: Path
    # the relative `local_filesystem` location under the root
    location: str
    weights_digest: str
    # (file name, size, sha256) as the manifest records them
    files: tuple[tuple[str, int, str], ...]
    # False when an identical copy was already there (this call wrote nothing)
    written: bool


def _same(found: object, expected: str) -> bool:
    return type(found) is str and found.isascii() and hmac.compare_digest(found, expected)


def verify_materialised_copy(approved_root: Path, location: str, weights_digest: str) -> bool:
    """True when `<approved_root>/<location>` resolves, as serving resolves it, to exactly
    `weights_digest` (`sha256:<FTF-0304 local-manifest digest>`). Never raises."""
    try:
        resolved = resolve_local_artifact(approved_root, location)
    except (LocalArtifactResolutionError, OSError, ValueError):
        return False
    return _same(f"sha256:{resolved.manifest_sha256}", weights_digest)


def _manifest(
    storage: PackageStorage,
    manifest_uri: str,
    organization_id: uuid.UUID,
    weights_digest: str,
    s3: S3Client,
) -> dict[str, Any]:
    try:
        body = read_package_manifest(
            storage, manifest_uri, organization_id=organization_id, client=s3
        )
        document = json.loads(body.decode("ascii"))
    except AdapterRegistrationError as refused:
        raise MaterialiseError(refused.code, refused.reason) from None
    except (ValueError, RecursionError):
        raise MaterialiseError("package_verify_failed", "stored_manifest_unreadable") from None
    if (
        type(document) is not dict
        # the bytes FTF-0715-P2 stored are the canonical serialisation: any other byte is a change
        or json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii") != body
        or document.get("schema") not in (PACKAGE_SCHEMA,)
        or not _same(document.get("manifest_sha256"), manifest_sha256(document))
        # its package id is the one the key names (the URI is canonical: `_manifest_key`)
        or uuid.UUID(hex=str(document["manifest_sha256"])[:32])
        != uuid.UUID(manifest_uri.rsplit("/", 2)[-2])
    ):
        raise MaterialiseError("package_verify_failed", "stored_manifest_is_not_this_package")
    if not _same(document.get("weights_digest"), weights_digest):
        raise MaterialiseError("package_verify_failed", "package_is_not_the_registered_version")
    files = document.get("files")
    if (
        type(files) is not list
        or not all(
            type(row) is list
            and len(row) == 3
            and type(row[0]) is str
            and type(row[1]) is int
            and type(row[2]) is str
            for row in files
        )
        or sorted(row[0] for row in files) != sorted(PACKAGED_FILES)
    ):
        raise MaterialiseError("package_verify_failed", "stored_manifest_files_are_not_a_package")
    return document


def _read_files(
    storage: PackageStorage, manifest_uri: str, files: list[list[Any]], s3: S3Client
) -> list[tuple[str, bytes]]:
    key_prefix = manifest_uri[len(f"s3://{storage.bucket}/") : -len(MANIFEST_FILE)]
    bodies = []
    for name, size, sha in files:
        try:
            body, _meta = s3.get_object(
                storage.bucket, key_prefix + name, sse_c_headers=storage.sse_c_headers()
            )
        except (S3Error, OSError):
            raise MaterialiseError(
                "package_storage_unavailable", "object_store_refused_a_file_read"
            ) from None
        if len(body) != size or not _same(hashlib.sha256(body).hexdigest(), sha):
            raise MaterialiseError("package_verify_failed", "stored_object_differs_from_manifest")
        bodies.append((name, body))
    return bodies


def _write_tree(directory: Path, bodies: list[tuple[str, bytes]]) -> None:
    for name, body in bodies:
        fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _root(approved_root: Path) -> Path:
    try:
        if approved_root.is_symlink() or not approved_root.is_dir():
            raise OSError
        return approved_root.resolve()  # a directory that exists (checked just above)
    except OSError:
        raise MaterialiseError("approved_root_unusable", "root_is_not_a_plain_directory") from None


def _plain_parent(root: Path, location: str) -> Path:
    """The destination's parent, made one level at a time under `root`: every level must be a
    plain directory (never a symlink, never a file), so no write can leave the root. Checked
    before anything is read from storage."""
    parent = root
    for part in location.split("/")[:-1]:
        parent = parent / part
        try:
            parent.mkdir(mode=0o750)
        except FileExistsError:
            pass
        except OSError:
            raise MaterialiseError("approved_root_unusable", "root_is_not_writable") from None
        try:
            if not stat.S_ISDIR(os.lstat(parent).st_mode):
                raise OSError
        except OSError:
            raise MaterialiseError(
                "approved_root_unusable", "a_level_under_the_root_is_not_a_plain_directory"
            ) from None
    return parent


def materialise_adapter_package(
    storage: PackageStorage,
    *,
    organization_id: uuid.UUID,
    manifest_uri: str,
    weights_digest: str,
    approved_root: Path,
    client: S3Client | None = None,
) -> MaterialisedAdapter:
    """See the module docstring. `manifest_uri` and `weights_digest` are the registered version's
    artifact `source_uri` and `weights_digest`."""
    location = materialised_location(manifest_uri)
    if location is None or location.split("/")[1] != str(organization_id):
        raise MaterialiseError("package_invalid", "not_this_organizations_adapter_package")
    root = _root(approved_root)
    parent = _plain_parent(root, location)
    destination = parent / location.rsplit("/", 1)[-1]
    s3 = client if client is not None else storage.client()
    document = _manifest(storage, manifest_uri, organization_id, weights_digest, s3)
    recorded = tuple((row[0], row[1], row[2]) for row in document["files"])

    def existing() -> MaterialisedAdapter:
        if not verify_materialised_copy(root, location, weights_digest):
            raise MaterialiseError("materialised_copy_differs", "destination_is_not_this_package")
        return MaterialisedAdapter(root, location, weights_digest, recorded, False)

    if destination.exists() or destination.is_symlink():
        return existing()
    bodies = _read_files(storage, manifest_uri, document["files"], s3)
    staging = parent / f".staging-{destination.name}-{uuid.uuid4().hex}"
    try:
        staging.mkdir(mode=0o750)
    except OSError:
        raise MaterialiseError("approved_root_unusable", "root_is_not_writable") from None
    try:
        try:
            _write_tree(staging, bodies)
        except OSError:  # disk full, a quota, an I/O error: typed, the staging tree removed
            raise MaterialiseError("approved_root_unusable", "copy_not_written") from None
        try:
            os.rename(staging, destination)
        except OSError:
            # another materialisation of this version renamed first: verify its copy instead.
            # No copy there means the rename itself failed: never reported as materialised.
            if not (destination.exists() or destination.is_symlink()):
                raise MaterialiseError("approved_root_unusable", "copy_not_renamed") from None
            return existing()
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(staging)
    if not verify_materialised_copy(root, location, weights_digest):
        shutil.rmtree(destination, ignore_errors=True)
        raise MaterialiseError("package_verify_failed", "copy_does_not_resolve_to_the_digest")
    return MaterialisedAdapter(root, location, weights_digest, recorded, True)


def _registered(
    session_factory: Any, context: TenantContext, project_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[str, str]:
    """(manifest URI, weights digest) of a factory-trained adapter package version, read under
    row-level security; `not_a_factory_adapter` for anything else, one answer."""
    refused = MaterialiseError("not_a_factory_adapter", "no_factory_adapter_package_version")
    with tenant_scoped_session_for(session_factory, context) as session:
        try:
            version = get_model_version(session, context, project_id, version_id)
            if version.trainable_artifact_id is None:
                raise refused
            artifact = get_artifact(session, context, version.trainable_artifact_id)
        except (ModelVersionNotFoundError, ArtifactNotFoundError):
            raise refused from None
        if (
            version.import_kind != "adapter"
            or version.origin != "factory_trained"
            or not version.adapter_only
            or not is_adapter_package(artifact.source_type, artifact.source_uri)
            or type(version.weights_digest) is not str
        ):
            raise refused
        # The digest that binds is the version's (`model_versions` is immutable to the app role);
        # the artifact row is not (sovra_app may UPDATE it), so a row re-digested to match a
        # changed copy is refused here, before any read or load, and is never the reference.
        if not _same(artifact.weights_digest, version.weights_digest):
            raise MaterialiseError("package_verify_failed", "artifact_row_differs_from_the_version")
        return artifact.source_uri, version.weights_digest


def _audit(
    session_factory: Any,
    context: TenantContext,
    actor: ActorInfo,
    action: str,
    version_id: uuid.UUID,
    details: dict[str, object],
) -> None:
    session: Session
    with tenant_scoped_session_for(session_factory, context) as session:
        write_audit_event(
            session,
            organization_id=context.organization_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            action=action,
            resource_type="model_version",
            resource_id=str(version_id),
            request_id=actor.request_id,
            details=details,
        )


def materialise_version(
    session_factory: Any,
    storage: PackageStorage,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    approved_root: Path,
    serving_roots: tuple[Path, ...],
    actor: ActorInfo,
    client: S3Client | None = None,
) -> MaterialisedAdapter:
    """See the module docstring."""
    context = TenantContext(organization_id=organization_id)
    try:
        if approved_root not in serving_roots:
            raise MaterialiseError("approved_root_not_a_serving_root", "root_is_not_configured")
        try:
            manifest_uri, weights_digest = _registered(
                session_factory, context, project_id, model_version_id
            )
        except SQLAlchemyError:
            raise MaterialiseError("registry_unavailable", "registry_read_failed") from None
        location = materialised_location(manifest_uri)
        if location is not None and any(
            (root / location).exists() for root in serving_roots if root != approved_root
        ):
            raise MaterialiseError("materialised_copy_ambiguous", "copy_under_another_root")
        done = materialise_adapter_package(
            storage,
            organization_id=organization_id,
            manifest_uri=manifest_uri,
            weights_digest=weights_digest,
            approved_root=approved_root,
            client=client,
        )
    except MaterialiseError as refused:
        # the refusal stands even when the database does not take its audit event
        with contextlib.suppress(SQLAlchemyError):
            _audit(
                session_factory,
                context,
                actor,
                AUDIT_MATERIALISE_FAILED,
                model_version_id,
                {"project_id": str(project_id), "failure_code": refused.code},
            )
        raise
    try:
        _audit(
            session_factory,
            context,
            actor,
            AUDIT_MATERIALISED,
            model_version_id,
            {
                "project_id": str(project_id),
                "location": done.location,
                "weights_digest": done.weights_digest,
                "written": done.written,
            },
        )
    except SQLAlchemyError:
        # the copy is verified and stays (a re-run reuses it); the outcome is not reported done
        raise MaterialiseError("registry_unavailable", "audit_event_not_written") from None
    return done
