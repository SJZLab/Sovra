"""The worker's checkpoint publishing configuration and database pointer (FTF-0712-P3).

`publishing_from_environment` builds what `training-job run` publishes checkpoints with, or says
why it cannot (`CheckpointsUnconfigured`, which the run reports BLOCKED
`checkpoint_storage_unconfigured` before the lease is read, with nothing launched):

- the private checkpoint bucket: `SOVRA_CHECKPOINT_STORE_{SCHEME,HOST,PORT,REGION,ACCESS_KEY,
  SECRET_KEY,BUCKET}` (`object_store_settings_missing` / `_invalid`) and its customer key
  `SOVRA_CHECKPOINT_SSE_C_KEY`, 32 bytes base64 (`checkpoint_key_missing` / `_invalid`), as the
  adapter package store (`job_packaging`) is configured;
- the manifest signing key, read through the secret manager (FTF-0202 OpenBao) from the REFERENCE
  in `SOVRA_CHECKPOINT_SIGNING_KEY_REF`, never a plain value from the environment; at least 32
  bytes (`signing_key_ref_missing`, `signing_key_unresolved`, `signing_key_too_short`);
- the database the pointer is written to, as the restricted application role
  (`SOVRA_DATABASE_URL`; `database_not_configured`).

`SqlCheckpointPointer` is the publisher's pointer port over FTF-0712-P2's store
(`checkpoint_pointer_store.advance_pointer` / `checkpoint_head`), each call in its own
tenant-scoped transaction.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from app.services.storage_semantics_client import S3Credentials, S3Endpoint
from workers.training.checkpoint_object_store import CheckpointStorage, S3CheckpointStore
from workers.training.checkpoint_publisher import (
    CheckpointPublisher,
    CheckpointsUnconfigured,
    PointerRefused,
)

__all__ = [
    "ENV_VARS",
    "SIGNING_KEY_REF_ENV",
    "SSE_C_KEY_ENV",
    "CheckpointPublishing",
    "SqlCheckpointPointer",
    "publishing_from_environment",
]

ENV_VARS: Final = {
    "scheme": "SOVRA_CHECKPOINT_STORE_SCHEME",
    "host": "SOVRA_CHECKPOINT_STORE_HOST",
    "port": "SOVRA_CHECKPOINT_STORE_PORT",
    "region": "SOVRA_CHECKPOINT_STORE_REGION",
    "access_key": "SOVRA_CHECKPOINT_STORE_ACCESS_KEY",
    "secret_key": "SOVRA_CHECKPOINT_STORE_SECRET_KEY",
    "bucket": "SOVRA_CHECKPOINT_STORE_BUCKET",
}
SSE_C_KEY_ENV: Final = "SOVRA_CHECKPOINT_SSE_C_KEY"
SIGNING_KEY_REF_ENV: Final = "SOVRA_CHECKPOINT_SIGNING_KEY_REF"
DATABASE_URL_ENV: Final = "SOVRA_DATABASE_URL"
MIN_SIGNING_KEY_BYTES: Final = 32
_SSE_C_KEY_BYTES: Final = 32


class SqlCheckpointPointer:
    """FTF-0712-P2's pointer for one job under one lease, as the application role."""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        lease_id: uuid.UUID,
        holder_ref: str,
        fencing_epoch: int,
        request_id: str,
    ) -> None:
        self._factory = session_factory
        self._org = organization_id
        self._project = project_id
        self._job = job_id
        self._lease = lease_id
        self._holder = holder_ref
        self._epoch = fencing_epoch
        self._request_id = request_id

    def _session(self) -> Any:
        from app.db.tenant_context import TenantContext, tenant_scoped_session_for

        context = TenantContext(organization_id=self._org)
        return context, tenant_scoped_session_for(self._factory, context)

    def head_sha256(self) -> str | None:
        from app.training.checkpoint_pointer_store import checkpoint_head

        context, opened = self._session()
        with opened as session:
            head = checkpoint_head(session, context, self._job)
        return None if head is None else head.manifest_sha256

    def advance(
        self,
        *,
        generation: int,
        step: int,
        manifest_prefix: str,
        manifest_sha256: str,
        previous_manifest_sha256: str | None,
    ) -> None:
        from app.compute.device_lease_store import DeviceLeaseActor
        from app.training.checkpoint_pointer_store import CheckpointPointerError, advance_pointer
        from workers.training.heartbeat_binding import WORKER_ACTOR_ID

        actor = DeviceLeaseActor(
            actor_type="worker", actor_id=WORKER_ACTOR_ID, request_id=self._request_id
        )
        context, opened = self._session()
        try:
            with opened as session:
                advance_pointer(
                    session,
                    context,
                    project_id=self._project,
                    job_id=self._job,
                    lease_id=self._lease,
                    holder_ref=self._holder,
                    fencing_epoch=self._epoch,
                    generation=generation,
                    step=step,
                    manifest_prefix=manifest_prefix,
                    manifest_sha256=manifest_sha256,
                    previous_manifest_sha256=previous_manifest_sha256,
                    actor=actor,
                )
                session.commit()
        except CheckpointPointerError as refused:
            raise PointerRefused(refused.code) from None


@dataclass(frozen=True)
class CheckpointPublishing:
    """The run's checkpoint store, signing key and pointer database."""

    storage: CheckpointStorage
    signing_key: bytes = field(repr=False)
    session_factory: Callable[[], Any] = field(repr=False)
    request_id: str

    def publisher(
        self,
        *,
        organization_id: uuid.UUID,
        project_id: uuid.UUID,
        job_id: uuid.UUID,
        lease_id: uuid.UUID,
        holder_ref: str,
        fencing_epoch: int,
        generation: int,
        attempt_id: uuid.UUID,
        output_directory: Path,
        entry_for: Callable[[int, Sequence[tuple[str, int, str]]], Mapping[str, Any]],
        content_check: Callable[[int, Path], None],
        lease_alive: Callable[[], bool],
        poll_seconds: float,
    ) -> CheckpointPublisher:
        return CheckpointPublisher(
            store=S3CheckpointStore(self.storage, organization_id),
            pointer=SqlCheckpointPointer(
                self.session_factory,
                organization_id=organization_id,
                project_id=project_id,
                job_id=job_id,
                lease_id=lease_id,
                holder_ref=holder_ref,
                fencing_epoch=fencing_epoch,
                request_id=self.request_id,
            ),
            signing_key=self.signing_key,
            organization_id=organization_id,
            job_id=job_id,
            attempt_id=attempt_id,
            generation=generation,
            fencing_epoch=fencing_epoch,
            output_directory=output_directory,
            entry_for=entry_for,
            content_check=content_check,
            lease_alive=lease_alive,
            poll_seconds=poll_seconds,
        )


def _storage(environ: Mapping[str, str]) -> CheckpointStorage | str:
    values = {name: environ.get(var, "").strip() for name, var in ENV_VARS.items()}
    if any(not value for value in values.values()):
        return "object_store_settings_missing"
    port = values["port"]
    if values["scheme"] not in ("http", "https") or not (port.isdigit() and 0 < int(port) < 65536):
        return "object_store_settings_invalid"
    encoded = environ.get(SSE_C_KEY_ENV, "").strip()
    if not encoded:
        return "checkpoint_key_missing"
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return "checkpoint_key_invalid"
    if len(key) != _SSE_C_KEY_BYTES:
        return "checkpoint_key_invalid"
    try:
        return CheckpointStorage(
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
    except ValueError:  # a bucket name that is not one
        return "object_store_settings_invalid"


def _resolve_signing_key(environ: Mapping[str, str]) -> bytes | str:
    reference = environ.get(SIGNING_KEY_REF_ENV, "").strip()
    if not reference:
        return "signing_key_ref_missing"
    from packages.litellm_client.secret_manager_integration import (
        OpenBaoConfig,
        resolve_secret_ref,
    )

    try:
        value = resolve_secret_ref(reference, config=OpenBaoConfig.from_env(environ))
    except Exception:  # noqa: BLE001 -- any resolution failure fails closed, content-free
        return "signing_key_unresolved"
    key = value.encode("utf-8") if isinstance(value, str) else b""
    return key if len(key) >= MIN_SIGNING_KEY_BYTES else "signing_key_too_short"


def publishing_from_environment(
    environ: Mapping[str, str],
    *,
    request_id: str,
    resolve_signing_key: Callable[[Mapping[str, str]], bytes | str] = _resolve_signing_key,
) -> CheckpointPublishing | CheckpointsUnconfigured:
    """The run's checkpoint publishing, or why it has none (see the module docstring)."""
    storage = _storage(environ)
    if isinstance(storage, str):
        return CheckpointsUnconfigured(storage)
    key = resolve_signing_key(environ)
    if isinstance(key, str):
        return CheckpointsUnconfigured(key)
    url = environ.get(DATABASE_URL_ENV, "").strip()
    if not url:
        return CheckpointsUnconfigured("database_not_configured")
    from packages.security.boundary_database import create_platform_engine
    from sqlalchemy.orm import sessionmaker

    from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
    from workers.training.heartbeat_binding import STORE_CONNECT_ARGS

    engine = create_platform_engine(url, connect_args=STORE_CONNECT_ARGS)
    install_tenant_pool_reset_guard(engine)
    return CheckpointPublishing(
        storage=storage,
        signing_key=key,
        session_factory=sessionmaker(bind=engine),
        request_id=request_id,
    )
