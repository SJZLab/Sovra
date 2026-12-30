"""The final adapter reloaded for actual inference (FTF-0716 slice P2;
FINE_TUNING_FACTORY_RELEASE_1.md Sections 13-17, 68, 77; CAP-09): the materialised package (slice
P1) loaded on CPU over its verified base with PEFT, and asked the serving probe's fixed question.

`probe_reload_version` is the worker's entry (`training-job reload-probe`):

1. the registry is read as the restricted app role under the tenant's row-level security: the
   version must be a factory-trained adapter package (`artifact_reload_inference._registered`: one
   answer, `not_a_factory_adapter`; an artifact row whose digest differs from the version's is
   `package_verify_failed`), and its base is the version it was registered against
   (`parent_model_version_id`, bound to the package's base digest at registration): a full-weight
   version whose `local_filesystem` artifact is `ready` and carries the version's digest, else
   `base_not_servable` (the only bases serving runs, `approve_for_serving`);
2. both copies are found and verified the way serving verifies them (FTF-0304
   `resolve_local_artifact`, digest bound to each version's immutable `weights_digest`): the
   adapter's materialised copy and the base's copy must each sit under exactly ONE serving root
   and resolve to that digest (`materialised_copy_missing` / `materialised_copy_ambiguous` /
   `package_verify_failed` for the adapter, `base_not_servable` for the base);
3. the child (`adapters/axolotl_adapter/reload_probe.py`, the trainer's pinned interpreter and
   offline environment built from nothing, no GPU visible, bounded in time) loads the base, then
   the base with the adapter, from exactly those two directories (each resolved once to its real
   directory, which must lie inside its root: a later symlink swap cannot redirect the child),
   and answers `PARITY_PROMPT` (the FTF-1003 serving probe's own question) rendered with the
   package's chat template, decoded greedily (temperature 0, seed 0, 16 new tokens); the rendered
   prompt's token ids are kept with the answer;
4. both copies are verified again after the child exits: a copy whose files changed while it was
   loaded is refused (the answer would not be the verified copy's);
5. the adapter must change the model: the largest change it makes to any logit of one fixed
   teacher-forced sequence (the prompt followed by the base's answer) finite and above zero, else
   `adapter_not_applied`. The greedy answers themselves are not the test (a real adapter may
   legitimately give the base's answer to a one-word question) but are recorded: the
   adapted answer's token ids and sha256 are the reference FTF-1004-F1 compares a served route's
   answer with, on the same serving profile.

The result (`ReloadProbe`) binds the answer to the adapter version and digest, the base version
and digest, the probe prompt's sha256, the decoding parameters' sha256 and the serving profile
(`cpu-peft`, never simulated). It writes no status: a reload probe is a smoke check, never a
qualification (slice P4 records it; only FTF-0611's sealed run qualifies). The outcome is one
content-free audit event by the training worker (`adapter_reload.probe` or
`adapter_reload.probe_failed`: digests, hashes and the failure code, never the answer text); a
refusal stands even when the database will not take its audit event, and a probe whose audit event
is not written is `registry_unavailable`. Every refusal is a typed `ReloadProbeError`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import shutil
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from sqlalchemy.exc import SQLAlchemyError

from app.artifacts.adapter_package_identity import materialised_location
from app.artifacts.artifact_crud import ActorInfo, ArtifactNotFoundError, get_artifact
from app.auth.audit_event_writer import write_audit_event
from app.db.tenant_context import TenantContext, tenant_scoped_session_for
from app.model_versions.adapter_reload_record import (
    SMOKE_FAILED,
    SMOKE_PASSED,
    AdapterReloadRecordError,
    add_reload_record,
    latest_reload_record,
)
from app.model_versions.model_version_crud import ModelVersionNotFoundError, get_model_version
from workers.deploy.adapters.vllm_adapter.lora_loading import PARITY_DECODING, PARITY_PROMPT
from workers.training import artifact_reload_inference as ari
from workers.training.adapters.axolotl_adapter import supervisor as sv

__all__ = [
    "AUDIT_PROBED",
    "AUDIT_PROBE_FAILED",
    "DECODING",
    "RELOAD_PROBE_ERROR_CODES",
    "RELOAD_PROBE_SECONDS",
    "SERVING_PROFILE",
    "ChildAnswers",
    "ReloadProbe",
    "ReloadProbeError",
    "probe_reload",
    "probe_reload_version",
    "reload_status_version",
]

RELOAD_PROBE_ERROR_CODES: Final = (
    "adapter_not_applied",
    "base_not_servable",
    "materialised_copy_ambiguous",
    "materialised_copy_missing",
    "not_a_factory_adapter",
    "package_verify_failed",
    "registry_unavailable",
    "reload_failed",
    "reload_timed_out",
    "serving_root_invalid",
)
PROBE_CHILD: Final = Path(sv.__file__).resolve().with_name("reload_probe.py")
RELOAD_PROBE_SECONDS: Final = 600
SERVING_PROFILE: Final = "cpu-peft"
# The FTF-1003 serving probe's own decoding (`LoraEngineProbe`: greedy, seeded, 16 new tokens),
# taken from it, not restated: the reference answer is recorded under exactly what serving asks.
DECODING: Final[Mapping[str, int]] = PARITY_DECODING
AUDIT_PROBED: Final = "adapter_reload.probe"
AUDIT_PROBE_FAILED: Final = "adapter_reload.probe_failed"


class ReloadProbeError(Exception):
    """A typed refusal: `code` (one of RELOAD_PROBE_ERROR_CODES) and a content-free `reason`."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class ReloadProbe:
    """What the adapter answered on CPU, and everything that answer is bound to."""

    model_version_id: uuid.UUID
    adapter_location: str
    adapter_weights_digest: str
    base_model_version_id: uuid.UUID
    base_location: str
    base_weights_digest: str
    probe_prompt_sha256: str
    decoding_sha256: str
    serving_profile: str
    simulated: bool
    prompt_token_ids: tuple[int, ...]
    answer_token_ids: tuple[int, ...]
    answer_sha256: str
    base_answer_sha256: str
    max_logit_delta: float
    adapter_tensors: int


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical(value: Mapping[str, object]) -> str:
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"))


PROBE_PROMPT_SHA256: Final = _sha256_text(PARITY_PROMPT)
DECODING_SHA256: Final = _sha256_text(_canonical(DECODING))


@dataclass(frozen=True)
class ChildAnswers:
    """What the child reported, judged: the prompt's token ids as the package's chat template
    renders `PARITY_PROMPT`, each model's greedy answer, the largest logit change, the tensors."""

    prompt_ids: tuple[int, ...]
    adapted_ids: tuple[int, ...]
    base_ids: tuple[int, ...]
    max_logit_delta: float
    adapter_tensors: int


@dataclass(frozen=True)
class _Copies:
    adapter_root: Path
    adapter_location: str
    adapter_digest: str
    base_version_id: uuid.UUID
    base_root: Path
    base_location: str
    base_digest: str


def _verified(root: Path, location: str, digest: str) -> bool:
    """The copy at `root/location` resolves (FTF-0304) to `digest` now."""
    return ari.verify_materialised_copy(root, location, digest)


def _one_root(roots: tuple[Path, ...], location: str) -> list[Path]:
    return [root for root in roots if (root / location).exists() or (root / location).is_symlink()]


def _real_directory(root: Path, location: str) -> Path | None:
    """The copy's real directory, resolved once (the child is handed this path, so a symlink swapped
    into a parent directory later cannot redirect it), or None when it is not inside the root."""
    try:
        real = (root / location).resolve(strict=True)
        inside = real.is_relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError):
        return None
    return real if inside and real.is_dir() else None


def _base_of(
    session_factory: Any, context: TenantContext, project_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[uuid.UUID, str, str]:
    """(base version id, its artifact's relative location, its digest): the full-weight version the
    adapter was registered against, served from a local copy (`approve_for_serving`'s bases)."""
    refused = ReloadProbeError("base_not_servable", "base_is_not_a_local_full_weight_version")
    with tenant_scoped_session_for(session_factory, context) as session:
        adapter = get_model_version(session, context, project_id, version_id)
        if adapter.parent_model_version_id is None:
            raise refused
        try:
            base = get_model_version(session, context, project_id, adapter.parent_model_version_id)
            if base.trainable_artifact_id is None:
                raise refused
            artifact = get_artifact(session, context, base.trainable_artifact_id)
        except (ModelVersionNotFoundError, ArtifactNotFoundError):
            raise refused from None
        if (
            base.import_kind != "full_weight"
            or base.adapter_only
            or type(base.weights_digest) is not str
            or artifact.source_type != "local_filesystem"
            or artifact.status != "ready"
        ):
            raise refused
        if not ari._same(artifact.weights_digest, base.weights_digest):
            raise ReloadProbeError(
                "base_not_servable", "base_artifact_row_differs_from_the_version"
            )
        return base.id, artifact.source_uri, base.weights_digest


def _locate(
    session_factory: Any,
    context: TenantContext,
    project_id: uuid.UUID,
    version_id: uuid.UUID,
    serving_roots: tuple[Path, ...],
) -> _Copies:
    try:
        manifest_uri, adapter_digest = ari._registered(
            session_factory, context, project_id, version_id
        )
        base_id, base_location, base_digest = _base_of(
            session_factory, context, project_id, version_id
        )
    except ari.MaterialiseError as refused:
        raise ReloadProbeError(refused.code, refused.reason) from None
    except SQLAlchemyError:
        raise ReloadProbeError("registry_unavailable", "registry_read_failed") from None
    location = materialised_location(manifest_uri)
    if location is None:
        raise ReloadProbeError("not_a_factory_adapter", "no_factory_adapter_package_version")
    found = _one_root(serving_roots, location)
    if not found:
        raise ReloadProbeError("materialised_copy_missing", "no_copy_under_a_serving_root")
    if len(found) != 1:
        raise ReloadProbeError("materialised_copy_ambiguous", "copy_under_more_than_one_root")
    if not _verified(found[0], location, adapter_digest):
        raise ReloadProbeError("package_verify_failed", "copy_does_not_resolve_to_the_digest")
    bases = _one_root(serving_roots, base_location)
    if len(bases) != 1 or not _verified(bases[0], base_location, base_digest):
        raise ReloadProbeError("base_not_servable", "base_copy_not_verified_under_one_root")
    return _Copies(
        found[0], location, adapter_digest, base_id, bases[0], base_location, base_digest
    )


def _token_ids(value: object) -> tuple[int, ...] | None:
    if type(value) is not list or not all(type(item) is int and item >= 0 for item in value):
        return None
    return tuple(value)


def _child_result(log: Path) -> object:
    """The child's verdict: the last line of its log that is a JSON object, or None."""
    for line in reversed(log.read_text("utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def probe_reload(
    *,
    base_directory: Path,
    adapter_directory: Path,
    interpreter: str,
    seconds: float = RELOAD_PROBE_SECONDS,
) -> ChildAnswers:
    """Runs the child on the two directories and judges its report, or a typed refusal
    (`reload_failed`, `reload_timed_out`, `adapter_not_applied`)."""
    work = Path(tempfile.mkdtemp(prefix="sovra-reload-"))
    try:
        (work / "cwd").mkdir()
        (work / "home").mkdir()
        request = work / "request.json"
        request.write_text(
            json.dumps(
                {
                    "prompt": PARITY_PROMPT,
                    "seed": DECODING["seed"],
                    "max_new_tokens": DECODING["max_tokens"],
                }
            ),
            "utf-8",
        )
        log = work / "reload_probe.log"
        environment = sv.child_environment(
            work, interpreter=interpreter, gpu_indices=(), temporary=work
        )
        argv = [interpreter, "-I", str(PROBE_CHILD), str(base_directory), str(adapter_directory)]
        try:
            code, _seconds = sv._run_child(
                [*argv, str(request)],
                environment=environment,
                cwd=work / "cwd",
                log_path=log,
                seconds=seconds,
            )
        except sv.AxolotlRunError as stopped:
            if stopped.code == "time_limit_exceeded":
                raise ReloadProbeError(
                    "reload_timed_out", "reload_probe_exceeded_its_time"
                ) from None
            raise ReloadProbeError("reload_failed", "reload_probe_could_not_start") from None
        result = _child_result(log)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if code != 0 or type(result) is not dict or result.get("loaded") is not True:
        raise ReloadProbeError("reload_failed", "adapter_did_not_load_over_the_base")
    prompt = _token_ids(result.get("prompt_ids"))
    adapted, base = _token_ids(result.get("adapted_ids")), _token_ids(result.get("base_ids"))
    tensors, delta = result.get("adapter_tensors"), result.get("max_logit_delta")
    if not prompt or adapted is None or base is None or type(tensors) is not int or tensors < 1:
        raise ReloadProbeError("reload_failed", "reload_probe_report_invalid")
    # a non-finite logit anywhere makes the largest change NaN or infinite (the child takes the max)
    if type(delta) is not float or not math.isfinite(delta):
        raise ReloadProbeError("adapter_not_applied", "adapted_logits_not_finite")
    if delta <= 0.0:
        raise ReloadProbeError("adapter_not_applied", "adapter_does_not_change_the_model")
    return ChildAnswers(prompt, adapted, base, delta, tensors)


def _answer_sha256(ids: tuple[int, ...]) -> str:
    return _sha256_text(json.dumps(list(ids), separators=(",", ":")))


def _audit(
    session_factory: Any,
    context: TenantContext,
    actor: ActorInfo,
    action: str,
    version_id: uuid.UUID,
    details: dict[str, object],
    record: dict[str, Any] | None = None,
) -> None:
    """The audit event, and (FTF-0716-P4) the reload record when the probe ran, in ONE transaction:
    neither is written without the other."""
    with tenant_scoped_session_for(session_factory, context) as session:
        if record is not None:
            add_reload_record(session, context, **record)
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


def probe_reload_version(
    session_factory: Any,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    serving_roots: tuple[Path, ...],
    actor: ActorInfo,
    interpreter: str,
    run: Callable[..., ChildAnswers] = probe_reload,
) -> ReloadProbe:
    """See the module docstring."""
    context = TenantContext(organization_id=organization_id)
    copies: _Copies | None = None
    ran = False
    try:
        if not serving_roots or not all(root.is_absolute() for root in serving_roots):
            raise ReloadProbeError("serving_root_invalid", "serving_roots_must_be_absolute")
        copies = _locate(session_factory, context, project_id, model_version_id, serving_roots)
        adapter_directory = _real_directory(copies.adapter_root, copies.adapter_location)
        if adapter_directory is None:
            raise ReloadProbeError("package_verify_failed", "copy_is_not_a_directory_in_its_root")
        base_directory = _real_directory(copies.base_root, copies.base_location)
        if base_directory is None:
            raise ReloadProbeError("base_not_servable", "base_is_not_a_directory_in_its_root")
        ran = True
        answers = run(
            base_directory=base_directory,
            adapter_directory=adapter_directory,
            interpreter=interpreter,
        )
        # the answer is the verified copies' only if neither changed while the child read them
        if not _verified(copies.adapter_root, copies.adapter_location, copies.adapter_digest):
            raise ReloadProbeError("package_verify_failed", "copy_changed_during_the_reload")
        if not _verified(copies.base_root, copies.base_location, copies.base_digest):
            raise ReloadProbeError("base_not_servable", "base_changed_during_the_reload")
    except ReloadProbeError as refused:
        # a probe that ran and failed is recorded (smoke_failed): a newer failure supersedes an
        # older pass; a refusal before the child ran has no binding to record
        failed = None
        if ran and copies is not None:
            failed = _record_of(project_id, model_version_id, copies, actor, SMOKE_FAILED)
            failed["failure_code"] = refused.code
        with contextlib.suppress(SQLAlchemyError):
            _audit(
                session_factory,
                context,
                actor,
                AUDIT_PROBE_FAILED,
                model_version_id,
                {
                    "project_id": str(project_id),
                    "failure_code": refused.code,
                    "serving_profile": SERVING_PROFILE,
                },
                record=failed,
            )
        raise
    probe = ReloadProbe(
        model_version_id=model_version_id,
        adapter_location=copies.adapter_location,
        adapter_weights_digest=copies.adapter_digest,
        base_model_version_id=copies.base_version_id,
        base_location=copies.base_location,
        base_weights_digest=copies.base_digest,
        probe_prompt_sha256=PROBE_PROMPT_SHA256,
        decoding_sha256=DECODING_SHA256,
        serving_profile=SERVING_PROFILE,
        simulated=False,
        prompt_token_ids=answers.prompt_ids,
        answer_token_ids=answers.adapted_ids,
        answer_sha256=_answer_sha256(answers.adapted_ids),
        base_answer_sha256=_answer_sha256(answers.base_ids),
        max_logit_delta=answers.max_logit_delta,
        adapter_tensors=answers.adapter_tensors,
    )
    passed = _record_of(project_id, model_version_id, copies, actor, SMOKE_PASSED)
    passed.update(
        max_logit_delta=probe.max_logit_delta,
        answer_sha256=probe.answer_sha256,
        base_answer_sha256=probe.base_answer_sha256,
        answer_token_ids=list(probe.answer_token_ids),
    )
    try:
        _audit(
            session_factory,
            context,
            actor,
            AUDIT_PROBED,
            model_version_id,
            {
                "project_id": str(project_id),
                "adapter_weights_digest": probe.adapter_weights_digest,
                "base_model_version_id": str(probe.base_model_version_id),
                "base_weights_digest": probe.base_weights_digest,
                "probe_prompt_sha256": probe.probe_prompt_sha256,
                "decoding_sha256": probe.decoding_sha256,
                "serving_profile": probe.serving_profile,
                "simulated": probe.simulated,
                "answer_sha256": probe.answer_sha256,
                "base_answer_sha256": probe.base_answer_sha256,
                "status": SMOKE_PASSED,
                "max_logit_delta": probe.max_logit_delta,
            },
            record=passed,
        )
    except SQLAlchemyError:
        raise ReloadProbeError("registry_unavailable", "audit_event_not_written") from None
    return probe


def _record_of(
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    copies: _Copies,
    actor: ActorInfo,
    status: str,
) -> dict[str, Any]:
    """The reload record's fields for this probe's binding (FTF-0716-P4); a failure carries no
    answers and no change (the child's result was not judged a pass)."""
    return {
        "project_id": project_id,
        "model_version_id": model_version_id,
        "base_model_version_id": copies.base_version_id,
        "adapter_weights_digest": copies.adapter_digest,
        "base_weights_digest": copies.base_digest,
        "probe_prompt_sha256": PROBE_PROMPT_SHA256,
        "decoding_sha256": DECODING_SHA256,
        "serving_profile": SERVING_PROFILE,
        "simulated": False,
        "status": status,
        "failure_code": None,
        "max_logit_delta": None,
        "answer_sha256": None,
        "base_answer_sha256": None,
        "answer_token_ids": None,
        "created_by": actor.actor_id,
    }


@dataclass(frozen=True)
class ReloadStatus:
    """What the newest reload record of a version's binding says (FTF-0716-P4)."""

    model_version_id: uuid.UUID
    serving_profile: str
    status: str
    max_logit_delta: float | None
    answer_sha256: str | None
    simulated: bool
    record_id: uuid.UUID


def reload_status_version(
    session_factory: Any,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID,
    serving_profile: str = SERVING_PROFILE,
) -> ReloadStatus:
    """`training-job reload-status`: the decision of the NEWEST record of the version's binding
    (its registered base's digest, the serving probe's prompt and decoding, the profile), read as
    the restricted app role under row-level security. A version that is not a factory adapter with
    a recorded base is `not_a_factory_adapter`; no record, a newest record that failed, or a
    simulated one are the reader's own codes (`app.model_versions.adapter_reload_record`)."""
    context = TenantContext(organization_id=organization_id)
    refused = ReloadProbeError("not_a_factory_adapter", "no_factory_adapter_package_version")
    try:
        with tenant_scoped_session_for(session_factory, context) as session:
            try:
                adapter = get_model_version(session, context, project_id, model_version_id)
                if not adapter.adapter_only or adapter.parent_model_version_id is None:
                    raise refused
                base = get_model_version(
                    session, context, project_id, adapter.parent_model_version_id
                )
            except ModelVersionNotFoundError:
                raise refused from None
            if type(base.weights_digest) is not str:
                raise refused
            try:
                newest = latest_reload_record(
                    session,
                    context,
                    project_id,
                    model_version_id,
                    serving_profile=serving_profile,
                    probe_prompt_sha256=PROBE_PROMPT_SHA256,
                    decoding_sha256=DECODING_SHA256,
                    base_weights_digest=base.weights_digest,
                )
            except AdapterReloadRecordError as unread:
                raise ReloadProbeError(unread.code, "newest_record_of_the_binding") from None
            return ReloadStatus(
                model_version_id=model_version_id,
                serving_profile=newest.serving_profile,
                status=newest.status,
                max_logit_delta=newest.max_logit_delta,
                answer_sha256=newest.answer_sha256,
                simulated=newest.simulated,
                record_id=newest.id,
            )
    except SQLAlchemyError:
        raise ReloadProbeError("registry_unavailable", "registry_read_failed") from None
