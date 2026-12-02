"""The training worker measures and records a preflight calibration (FTF-0703-P2).

`run_preflight_calibration` is the body of `python -m workers.training preflight-calibration`. In
order, and nothing is recorded unless every step passed:

1. read the stored experiment (FTF-0701, its config must still hash to `config_sha256`) and its base
   artifact, in one tenant-scoped app-role session (the path FTF-0702-P2 records through);
2. validate this machine (FTF-0705 `validate_nvidia_environment`) for the experiment's precision; a
   BLOCKED machine stops here with its FTF-0705 code (BLOCKED_EXTERNAL when there is no NVIDIA GPU);
3. build the probe request for the chosen qualified device from the resolved config;
4. verify the approved base artifact into a private work directory (FTF-0706 `verify_base_artifact`:
   every digest, listing, file and header);
5. run the real preflight probe on that device and parse its report strictly;
6. record the measurement for the experiment (migration 0053), with this worker's identity.

The verified files are removed afterwards whatever happens. Importing this module needs `apps/api`
on `sys.path`; `workers.training.__main__` adds it for this command only.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from packages.security.url_policy import ConnectionPolicy
from sqlalchemy.orm import Session

from app.artifacts.artifact_crud import ArtifactNotFoundError, get_artifact
from app.artifacts.private_s3_artifact_resolver import PrivateS3ConnectionConfig
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.training.auto_inputs_store import RecordingActor
from app.training.preflight_calibration_store import (
    PreflightCalibrationError,
    record_preflight_calibration,
)
from app.training.training_experiment_store import (
    TrainingExperimentError,
    get_training_experiment,
)
from workers.training.base_artifact_loading import (
    BaseArtifactLoadError,
    FetchFn,
    _fetch_in_boundary,
    verify_base_artifact,
)
from workers.training.nvidia_environment_validation import (
    EnvironmentRequirements,
    HostAccess,
    RealHostAccess,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.preflight_calibration import (
    CalibrationBlocked,
    MeasuredCalibration,
    calibration_request,
    measure_preflight_calibration,
)

__all__ = ["CalibrationRun", "run_preflight_calibration"]

WORKER_ACTOR_ID = "training-worker"

RequirementsFor = Callable[[str], EnvironmentRequirements]
Measure = Callable[..., MeasuredCalibration | CalibrationBlocked]


@dataclass(frozen=True)
class CalibrationRun:
    """The outcome: a recorded measurement (with its row id) or a typed refusal."""

    result: MeasuredCalibration | CalibrationBlocked
    calibration_id: uuid.UUID | None

    def to_dict(self) -> dict[str, object]:
        out = self.result.to_dict()
        if self.calibration_id is not None:
            out["calibration_id"] = str(self.calibration_id)
        return out


def _refused(code: str) -> CalibrationRun:
    return CalibrationRun(
        CalibrationBlocked(code=code, detail=f"refused: {code}", blocked_external=False), None
    )


def run_preflight_calibration(
    session_factory: Callable[[], Session],
    organization_id: uuid.UUID,
    *,
    project_id: uuid.UUID,
    experiment_id: uuid.UUID,
    device_index: int,
    requirements_for: RequirementsFor,
    connection: PrivateS3ConnectionConfig,
    work_dir: Path,
    worker_id: str,
    request_id: str,
    host: HostAccess | None = None,
    policy: ConnectionPolicy | None = None,
    fetch: FetchFn = _fetch_in_boundary,
    measure: Measure = measure_preflight_calibration,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CalibrationRun:
    context = TenantContext(organization_id=organization_id)
    with tenant_scoped_session_for(session_factory, context) as session:
        try:
            experiment = get_training_experiment(session, context, project_id, experiment_id)
            artifact = get_artifact(session, context, experiment.trainable_artifact_id)
        except TrainingExperimentError as refused:
            return _refused(refused.code)
        except ArtifactNotFoundError:
            return _refused("artifact_not_found")
        doc: dict[str, Any] = experiment.config_json
        config_sha256 = experiment.config_sha256
        session.expunge(artifact)
    access: HostAccess = host if host is not None else RealHostAccess()
    profile = validate_nvidia_environment(
        requirements_for(doc["precision"]["compute_dtype"]), access
    )
    directory = Path(work_dir) / f"preflight-{uuid.uuid4().hex}"
    request = calibration_request(
        profile,
        device_index=device_index,
        doc=doc,
        config_sha256=config_sha256,
        model_dir=str(directory),
    )
    if isinstance(request, CalibrationBlocked):
        return CalibrationRun(request, None)
    assert isinstance(profile, SupportedNvidiaProfile)
    try:
        try:
            verify_base_artifact(
                artifact, connection=connection, directory=directory, policy=policy, fetch=fetch
            )
        except BaseArtifactLoadError as refused:
            return _refused(refused.code)
        measured = measure(access, request, measured_at=now())
        if isinstance(measured, CalibrationBlocked):
            return CalibrationRun(measured, None)
        with tenant_scoped_session_for(session_factory, context) as session:
            try:
                row = record_preflight_calibration(
                    session,
                    context,
                    project_id=project_id,
                    experiment_id=experiment_id,
                    measured=measured,
                    worker_id=worker_id,
                    actor=RecordingActor(actor_id=WORKER_ACTOR_ID, request_id=request_id),
                )
            except PreflightCalibrationError as refused:
                return _refused(refused.code)
            return CalibrationRun(measured, row.id)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
