"""The training worker records the FTF-0702 AUTO inputs for the API (FTF-0702-P2).

There is no worker-to-API network path today: no route accepts a worker submission and no worker
service identity exists. The one path a worker already uses to write the API's store is the
tenant-scoped app-role database session of the device lease (FTF-0803-P2): `SOVRA_DATABASE_URL` is
the restricted `sovra_app` URL the API uses too, every unit of work sets the tenant before its first
statement, and row-level security (migration 0047) decides what it can see or write. This module
uses exactly that path; it invents no authentication. A network submission (a worker identity
authenticated by the API, Section 77.6 "service identity") is UNWIRED and belongs to the job
dispatch / worker runtime task (FTF-0801).

- `record_hardware_profile_result`: the `validate-environment` result (SUPPORTED, or BLOCKED with
  the failed probe), with this worker's identity (`SOVRA_TRAINING_WORKER_ID`).
- `record_artifact_inputs`: verifies the approved base artifact (FTF-0706 `verify_base_artifact`:
  every digest, listing, file and header), derives the `model_facts.v1` facts from those verified
  bytes, records them, then records the FTF-0510 token statistics of the locked split manifest's
  train records measured with that artifact's own verified tokenizer and chat template. The
  verified files are removed afterwards whatever happens.

Importing this module needs `apps/api` on `sys.path`; `workers.training.__main__` adds it for the
recording commands only.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from packages.security.boundary_database import create_platform_engine
from packages.security.url_policy import ConnectionPolicy
from sqlalchemy.orm import Session, sessionmaker

from app.artifacts.artifact_crud import ArtifactNotFoundError, get_artifact
from app.artifacts.private_s3_artifact_resolver import PrivateS3ConnectionConfig
from app.auth.tenant_isolation_query_guards import install_tenant_pool_reset_guard
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.training.auto_inputs_store import (
    AutoInputsRecordError,
    RecordingActor,
    record_hardware_profile,
    record_model_facts,
    record_token_statistics,
)
from workers.training.auto_input_derivation import analysis_tokenizer, derive_model_facts
from workers.training.base_artifact_loading import (
    FetchFn,
    _fetch_in_boundary,
    verify_base_artifact,
)
from workers.training.nvidia_environment_validation import (
    BlockedEnvironment,
    SupportedNvidiaProfile,
)

__all__ = [
    "DATABASE_URL_ENV",
    "WORKER_ACTOR_ID",
    "WORKER_ID_ENV",
    "RecordedArtifactInputs",
    "record_artifact_inputs",
    "record_hardware_profile_result",
    "session_factory_from_environment",
]

DATABASE_URL_ENV = "SOVRA_DATABASE_URL"
WORKER_ID_ENV = "SOVRA_TRAINING_WORKER_ID"
WORKER_ACTOR_ID = "training-worker"


def session_factory_from_environment(env: Mapping[str, str]) -> Callable[[], Session]:
    url = env.get(DATABASE_URL_ENV, "")
    if not url:
        raise ValueError(f"{DATABASE_URL_ENV} is not set")
    engine = create_platform_engine(url)
    install_tenant_pool_reset_guard(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _actor(request_id: str) -> RecordingActor:
    return RecordingActor(actor_id=WORKER_ACTOR_ID, request_id=request_id)


def record_hardware_profile_result(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    result: SupportedNvidiaProfile | BlockedEnvironment,
    *,
    worker_id: str,
    request_id: str,
) -> uuid.UUID:
    context = TenantContext(organization_id=organization_id)
    with tenant_scoped_session_for(session_factory, context) as session:
        row = record_hardware_profile(
            session, context, result=result, worker_id=worker_id, actor=_actor(request_id)
        )
        return row.id


@dataclass(frozen=True)
class RecordedArtifactInputs:
    model_facts_id: uuid.UUID
    token_statistics_id: uuid.UUID


def record_artifact_inputs(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    *,
    project_id: uuid.UUID,
    artifact_id: uuid.UUID,
    split_manifest_id: uuid.UUID,
    train_records: Mapping[str, Mapping[str, Any]],
    connection: PrivateS3ConnectionConfig,
    work_dir: Path,
    request_id: str,
    policy: ConnectionPolicy | None = None,
    # FTF-H027-P4b: base artifact loading's own default, through the declared boundary on
    # `training` when one is configured (plain FTF-H006 `guarded_fetch` when not).
    fetch: FetchFn = _fetch_in_boundary,
) -> RecordedArtifactInputs:
    """Verify, derive and record the model facts and token statistics. Any refusal propagates as
    the module's own typed error (`BaseArtifactLoadError`, `AutoInputDerivationError`,
    `AutoInputsRecordError`); nothing is recorded unless every step passed."""
    context = TenantContext(organization_id=organization_id)
    with tenant_scoped_session_for(session_factory, context) as session:
        try:
            artifact = get_artifact(session, context, artifact_id)
        except ArtifactNotFoundError:
            raise AutoInputsRecordError("artifact_not_found") from None
        session.expunge(artifact)
    directory = Path(work_dir) / f"auto-inputs-{uuid.uuid4().hex}"
    try:
        loaded = verify_base_artifact(
            artifact, connection=connection, directory=directory, policy=policy, fetch=fetch
        )
        facts = derive_model_facts(loaded)
        tokenizer = analysis_tokenizer(loaded)
        with tenant_scoped_session_for(session_factory, context) as session:
            facts_row = record_model_facts(session, context, facts, actor=_actor(request_id))
            tokens_row = record_token_statistics(
                session,
                context,
                project_id=project_id,
                split_manifest_id=split_manifest_id,
                train_records=train_records,
                tokenizer=tokenizer,
                tokenizer_revision=artifact.base_model_revision,
                actor=_actor(request_id),
            )
            return RecordedArtifactInputs(facts_row.id, tokens_row.id)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
