"""The training job's final adapter package (FTF-0715-P3; FINE_TUNING_FACTORY_RELEASE_1.md Sections
16, 17, 68, 77).

`training-job run` (`training_job.run_compiled_job`) hands a published job to a `StoragePackager`:
it reads the base facts `training-job prepare` recorded in the compiled job's manifest (under the
inputs digest the run verified; `final_adapter_packaging.base_refs_from_facts`), never resolving the
base again, and builds, stores and registers the candidate adapter version through FTF-0715-P1/P2
(`adapter_package_registration.package_and_register`) as the training worker's own identity
(`ActorInfo("worker", WORKER_ACTOR_ID, ...)`; the submitter stays on the submission's own trail).
Every refusal is recorded as one `adapter_package.failed` audit event and raised as
`training_job.PackagingRefused` with the step's own code. A database that fails under it is
`registry_unavailable` (its audit event written when the database takes it), never an untyped
crash; objects already stored stay, and the next run registers the same package.

`packager_from_environment` is the worker's configuration: the database (`SOVRA_DATABASE_URL`,
app role), the object store (`SOVRA_STORAGE_S3_*`, bucket `SOVRA_TRAINING_OBJECT_STORE_BUCKET`)
and the package key `SOVRA_ADAPTER_PACKAGE_SSE_C_KEY` (base64 of 32 bytes: a key of its own, never
the evaluation artifacts' key). Anything missing or malformed is a `PackagerUnconfigured` with a
stable reason, and the run never starts; no key value is ever echoed.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from packages.security.boundary_database import create_platform_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.artifacts.artifact_crud import ActorInfo
from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.services.storage_semantics_client import S3Client, S3Credentials, S3Endpoint
from workers.training.adapter_package_registration import (
    AdapterRegistrationError,
    PackageStorage,
    package_and_register,
    record_package_failure,
)
from workers.training.adapters.axolotl_adapter.config_compiler import CompiledJob
from workers.training.final_adapter_packaging import (
    BaseRefs,
    PackagingError,
    base_refs_from_facts,
)
from workers.training.heartbeat_binding import STORE_CONNECT_ARGS, WORKER_ACTOR_ID
from workers.training.object_store_probe import ENV_VARS
from workers.training.training_job import JobRequest, PackagerUnconfigured, PackagingRefused

__all__ = [
    "SSE_C_KEY_ENV",
    "StoragePackager",
    "packager_from_environment",
]

SSE_C_KEY_ENV: Final = "SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"
SSE_C_KEY_BYTES: Final = 32
REGISTRY_UNAVAILABLE: Final = "registry_unavailable"
DATABASE_URL_ENV: Final = "SOVRA_DATABASE_URL"


@dataclass(frozen=True)
class StoragePackager:
    """`training_job.JobPackager` on the real package store and registry."""

    storage: PackageStorage
    session_factory: Callable[[], Session]
    request_id: str
    client: S3Client | None = None

    def _actor(self) -> ActorInfo:
        return ActorInfo(actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=self.request_id)

    def _record(self, job: CompiledJob, request: JobRequest, code: str, reason: str) -> None:
        record_package_failure(
            self.session_factory,
            organization_id=request.organization_id,
            project_id=uuid.UUID(request.project_id),
            training_config_sha256=job.inputs.training_config_sha256,
            actor=self._actor(),
            code=code,
            reason=reason,
        )

    def _registry_unavailable(self, job: CompiledJob, request: JobRequest) -> PackagingRefused:
        try:
            self._record(job, request, REGISTRY_UNAVAILABLE, "database_error")
        except SQLAlchemyError:
            pass  # the database that failed cannot take the audit event either
        return PackagingRefused(REGISTRY_UNAVAILABLE, "database_error")

    def _base(self, job: CompiledJob, request: JobRequest) -> BaseRefs:
        try:
            return base_refs_from_facts(job.base_facts)
        except PackagingError as refused:
            try:
                self._record(job, request, refused.code, refused.reason)
            except SQLAlchemyError:
                raise self._registry_unavailable(job, request) from None
            raise PackagingRefused(refused.code, refused.reason) from None

    def check(self, job: CompiledJob, request: JobRequest) -> None:
        self._base(job, request)

    def package(self, job: CompiledJob, request: JobRequest) -> Mapping[str, Any]:
        base = self._base(job, request)
        try:
            registered = package_and_register(
                job_directory=request.job_directory,
                base=base,
                training_config_sha256=job.inputs.training_config_sha256,
                organization_id=request.organization_id,
                project_id=uuid.UUID(request.project_id),
                storage=self.storage,
                session_factory=self.session_factory,
                actor=self._actor(),
                client=self.client,
            )
        except AdapterRegistrationError as refused:  # recorded by package_and_register
            raise PackagingRefused(refused.code, refused.reason) from None
        except SQLAlchemyError:
            raise self._registry_unavailable(job, request) from None
        return {
            "model_version_id": str(registered.model_version_id),
            "trainable_artifact_id": str(registered.trainable_artifact_id),
            "parent_model_version_id": str(registered.parent_model_version_id),
            "version_number": registered.version_number,
            "weights_digest": registered.weights_digest,
            "manifest_uri": registered.manifest_uri,
            "created": registered.created,
        }


def _storage(environ: Mapping[str, str]) -> PackageStorage | str:
    values = {name: environ.get(var, "").strip() for name, var in ENV_VARS.items()}
    if any(not value for value in values.values()):
        return "object_store_settings_missing"
    port = values["port"]
    if values["scheme"] not in ("http", "https") or not (port.isdigit() and 0 < int(port) < 65536):
        return "object_store_settings_invalid"
    encoded = environ.get(SSE_C_KEY_ENV, "").strip()
    if not encoded:
        return "package_key_missing"
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return "package_key_invalid"
    if len(key) != SSE_C_KEY_BYTES:
        return "package_key_invalid"
    try:
        return PackageStorage(
            endpoint=S3Endpoint(
                scheme=values["scheme"],
                host=values["host"],
                port=int(port),
                region=values["region"],
            ),
            credentials=S3Credentials(
                access_key=values["access_key"], secret_key=values["secret_key"]
            ),
            bucket=values["bucket"],
            sse_c_key=key,
        )
    except ValueError:  # a bucket name that is not one (the key length is checked above)
        return "object_store_settings_invalid"


def packager_from_environment(
    environ: Mapping[str, str], *, request_id: str
) -> StoragePackager | PackagerUnconfigured:
    """The worker's packager, or why it has none (see the module docstring)."""
    url = environ.get(DATABASE_URL_ENV, "").strip()
    if not url:
        return PackagerUnconfigured("database_not_configured")
    storage = _storage(environ)
    if isinstance(storage, str):
        return PackagerUnconfigured(storage)
    engine = create_platform_engine(url, connect_args=STORE_CONNECT_ARGS)
    install_tenant_pool_reset_guard(engine)
    return StoragePackager(storage, sessionmaker(bind=engine), request_id)
