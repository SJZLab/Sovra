"""Recorded AUTO configuration inputs and the API's production AUTO input provider (FTF-0702-P2).

The FTF-0702 rule engine needs three inputs the API cannot compute itself (Section 70.2 keeps GPU
access and the base-artifact bytes in the training worker). The training worker records them here,
through the same tenant-scoped app-role database path its device lease uses (FTF-0803-P2); the
tables, guards and grants are migration 0046.

- `record_model_facts`: the `model_facts.v1` facts the worker derived from the verified base
  artifact (`workers/training/auto_input_derivation.py`). The artifact must be the caller's own,
  `ready`, license-accepted and at the same `weights_digest` (the database guard checks it again).
- `record_token_statistics`: runs the FTF-0510 analyzer itself (no caller supplies statistics, Law
  11) over the train records of a LOCKED split manifest, read through the certified FTF-0519
  `load_training_split` (live re-verification of the frozen hash, quality reports and grants). The
  supplied record contents must be exactly the manifest's train records: the same record ids, and
  each one's canonical sha256 equal to the frozen `normalized_sha256`. Immutable once recorded.
- `record_hardware_profile`: the worker's FTF-0705 `validate-environment` result (SUPPORTED, or
  BLOCKED with the failed probe) for the organization, with the worker identity, the time it was
  recorded and `expires_at = recorded_at + HARDWARE_PROFILE_TTL`.

`RecordedAutoInputs` is the router's production `AutoInputsProvider`. It reads, for the caller's
organization only (explicit predicate, and row-level security underneath):

- the model facts of exactly (artifact id, `sha256:<weights_digest>`, `model_facts.v1`);
- the token statistics of exactly (split manifest id, frozen hash, tokenizer revision) measured
  with the tokenizer and chat template the model facts name;
- the organization's latest hardware profile: SUPPORTED and not expired is used; BLOCKED is passed
  on as BLOCKED; expired is treated as absent.

A missing input is `None`, so the engine names it: `auto_model_facts_unavailable`,
`auto_hardware_profile_unavailable` / `auto_hardware_profile_blocked`,
`auto_token_statistics_unavailable` (Law 17: never guessed).

Every refusal is an `AutoInputsRecordError` whose text is its stable code only. Writers add one
content-free audit row each, in the caller's transaction.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, String, select
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, Session, mapped_column
from workers.data.canonical_conversation_normalizer import SCHEMA_VERSION as RECORD_SCHEMA_VERSION
from workers.data.tokenization_analysis import (
    ChatTemplateFastTokenizer,
    TokenizationAnalysisError,
    analyze_tokenization,
)
from workers.training.auto_config_rule_engine import (
    AutoInputs,
    ModelFacts,
    TokenStatistics,
    token_statistics_from_report,
)
from workers.training.auto_input_derivation import (
    MODEL_FACTS_DERIVATION_VERSION,
    DerivedModelFacts,
    HardwareResult,
    hardware_profile_from_dict,
    is_hardware_result,
)
from workers.training.training_config_schema import TrainingConfigError

from app.artifacts.artifact_crud import ArtifactNotFoundError, get_artifact
from app.auth.audit_event_writer import write_audit_event
from app.auth.organization_workspace_schema import Base
from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.datasets.dataset_split_manifest_store import SplitManifestError, load_training_split
from app.db.tenant_context import TenantContext

__all__ = [
    "HARDWARE_PROFILE_TTL",
    "AutoInputsRecordError",
    "AutoModelFactsRow",
    "AutoTokenStatisticsRow",
    "RecordedAutoInputs",
    "RecordingActor",
    "WorkerHardwareProfileRow",
    "record_hardware_profile",
    "record_model_facts",
    "record_token_statistics",
]

# How long a recorded hardware profile stays usable for AUTO. A worker re-runs
# `validate-environment --record-organization-id` at least this often (Section 19 preflight).
HARDWARE_PROFILE_TTL: Final = timedelta(hours=24)
# The analysis measures every record in full; over-length records are counted per bucket
# (`records_over`), never cut, so the engine can refuse with the truncation impact (Section 15.2).
_ANALYSIS_LIMIT: Final = 2**31 - 1
_HEX64_LEN: Final = 64
_SHA_PREFIX: Final = "sha256:"
_JSON = JSONB().with_variant(JSON(), "sqlite")


class AutoInputsRecordError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _fail(code: str) -> AutoInputsRecordError:
    return AutoInputsRecordError(code)


@dataclass(frozen=True)
class RecordingActor:
    actor_id: str
    request_id: str


class AutoModelFactsRow(Base):
    __tablename__ = "auto_model_facts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    trainable_artifact_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    weights_digest: Mapped[str] = mapped_column(String(71), nullable=False)
    derivation_version: Mapped[str] = mapped_column(String(32), nullable=False)
    model_family: Mapped[str] = mapped_column(String(64), nullable=False)
    parameter_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    max_context_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    method_support: Mapped[list[str]] = mapped_column(_JSON, nullable=False)
    quantization_support: Mapped[list[str]] = mapped_column(_JSON, nullable=False)
    supports_gradient_checkpointing: Mapped[bool] = mapped_column(Boolean, nullable=False)
    tokenizer_json_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_template_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_files: Mapped[list[list[str]]] = mapped_column(_JSON, nullable=False)
    source_files_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    recorded_by: Mapped[str] = mapped_column(String(200), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AutoTokenStatisticsRow(Base):
    __tablename__ = "auto_token_statistics"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    split_manifest_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    frozen_manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    tokenizer_revision: Mapped[str] = mapped_column(String(200), nullable=False)
    tokenizer_json_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_template_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    record_count: Mapped[int] = mapped_column(Integer, nullable=False)
    p50_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    p95_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    records_over: Mapped[list[int]] = mapped_column(_JSON, nullable=False)
    report_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    recorded_by: Mapped[str] = mapped_column(String(200), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorkerHardwareProfileRow(Base):
    __tablename__ = "worker_hardware_profiles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    worker_id: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    failed_probe: Mapped[str | None] = mapped_column(String(64), nullable=True)
    profile_json: Mapped[dict[str, Any]] = mapped_column(_JSON, nullable=False)
    profile_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    recorded_by: Mapped[str] = mapped_column(String(200), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    """A stored timestamp as an aware UTC datetime (a driver without zones returns it naive)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _canonical_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _actor(actor: object) -> RecordingActor:
    if (
        type(actor) is not RecordingActor
        or type(actor.actor_id) is not str
        or not 0 < len(actor.actor_id) <= 200
        or type(actor.request_id) is not str
        or not actor.request_id
    ):
        raise _fail("invalid_actor")
    return actor


def _audit(
    session: Session,
    context: TenantContext,
    actor: RecordingActor,
    action: str,
    resource: str,
    resource_id: uuid.UUID,
    details: dict[str, Any],
) -> None:
    write_audit_event(
        session,
        organization_id=context.organization_id,
        actor_type="worker",
        actor_id=actor.actor_id,
        action=action,
        resource_type=resource,
        resource_id=str(resource_id),
        request_id=actor.request_id,
        details=details,
    )


def _first(session: Session, context: TenantContext, statement: Any) -> Any:
    return execute_tenant_scoped(session, context.organization_id, statement).scalars().first()


def _all(session: Session, context: TenantContext, statement: Any) -> list[Any]:
    return list(execute_tenant_scoped(session, context.organization_id, statement).scalars().all())


def _measured_with(
    rows: list[AutoTokenStatisticsRow], tokenizer_sha: str, template_sha: str
) -> AutoTokenStatisticsRow | None:
    """The statistics measured with exactly this tokenizer and chat template (byte-exact)."""
    for row in rows:
        if hmac.compare_digest(row.tokenizer_json_sha256, tokenizer_sha) and hmac.compare_digest(
            row.chat_template_sha256, template_sha
        ):
            return row
    return None


# ------------------------------------------------------------------ model facts


def _facts_shape_ok(facts: DerivedModelFacts) -> bool:
    def strs(value: object) -> bool:
        return type(value) is tuple and all(type(v) is str and v for v in value)

    def hex64(value: object) -> bool:
        return type(value) is str and len(value) == _HEX64_LEN and value == value.lower()

    return (
        type(facts) is DerivedModelFacts
        and facts.derivation_version in (MODEL_FACTS_DERIVATION_VERSION,)
        and type(facts.model_family) is str
        and 0 < len(facts.model_family) <= 64
        and type(facts.parameter_count) is int
        and facts.parameter_count > 0
        and type(facts.max_context_tokens) is int
        and facts.max_context_tokens > 0
        and strs(facts.method_support)
        and strs(facts.quantization_support)
        and type(facts.supports_gradient_checkpointing) is bool
        and type(facts.weights_digest) is str
        and facts.weights_digest.startswith(_SHA_PREFIX)
        and hex64(facts.weights_digest[len(_SHA_PREFIX) :])
        and hex64(facts.tokenizer_json_sha256)
        and hex64(facts.chat_template_sha256)
        and hex64(facts.source_files_sha256)
        and type(facts.source_files) is tuple
        and len(facts.source_files) > 0
        and all(type(p) is tuple and len(p) == 2 and hex64(p[1]) for p in facts.source_files)
        and _canonical_source_sha(facts.source_files) == facts.source_files_sha256
    )


def _canonical_source_sha(files: tuple[tuple[str, str], ...]) -> str:
    return hashlib.sha256(
        json.dumps([list(p) for p in files], separators=(",", ":")).encode()
    ).hexdigest()


def _facts_columns(facts: DerivedModelFacts) -> dict[str, Any]:
    return {
        "weights_digest": facts.weights_digest,
        "derivation_version": facts.derivation_version,
        "model_family": facts.model_family,
        "parameter_count": facts.parameter_count,
        "max_context_tokens": facts.max_context_tokens,
        "method_support": list(facts.method_support),
        "quantization_support": list(facts.quantization_support),
        "supports_gradient_checkpointing": facts.supports_gradient_checkpointing,
        "tokenizer_json_sha256": facts.tokenizer_json_sha256,
        "chat_template_sha256": facts.chat_template_sha256,
        "source_files": [list(p) for p in facts.source_files],
        "source_files_sha256": facts.source_files_sha256,
    }


def record_model_facts(
    session: Session,
    context: TenantContext,
    facts: DerivedModelFacts,
    *,
    actor: RecordingActor,
    now: Callable[[], datetime] = _now,
) -> AutoModelFactsRow:
    """Store the derived facts of one of the caller's approved artifacts (idempotent)."""
    checked_actor = _actor(actor)
    if not _facts_shape_ok(facts):
        raise _fail("invalid_model_facts")
    try:
        artifact_id = uuid.UUID(facts.artifact_id)
        artifact = get_artifact(session, context, artifact_id)
    except (ValueError, ArtifactNotFoundError):
        raise _fail("artifact_not_found") from None
    if (
        artifact.status != "ready"
        or artifact.license_accepted_at is None
        or not hmac.compare_digest(str(artifact.weights_digest), facts.weights_digest)
    ):
        raise _fail("artifact_not_approved")
    columns = _facts_columns(facts)
    # The artifact's rows, then the one at exactly this digest and derivation version.
    existing = next(
        (
            r
            for r in _all(
                session,
                context,
                select(AutoModelFactsRow).where(
                    AutoModelFactsRow.organization_id == context.organization_id,
                    AutoModelFactsRow.trainable_artifact_id == artifact_id,
                ),
            )
            if hmac.compare_digest(r.weights_digest, facts.weights_digest)
            and hmac.compare_digest(r.derivation_version, facts.derivation_version)
        ),
        None,
    )
    if existing is not None:
        if any(getattr(existing, k) != v for k, v in columns.items()):
            raise _fail("model_facts_conflict")
        return existing
    row = AutoModelFactsRow(
        organization_id=context.organization_id,
        trainable_artifact_id=artifact_id,
        recorded_by=checked_actor.actor_id,
        recorded_at=now(),
        **columns,
    )
    session.add(row)
    session.flush()
    _audit(
        session,
        context,
        checked_actor,
        "auto_model_facts.record",
        "auto_model_facts",
        row.id,
        {
            "trainable_artifact_id": str(artifact_id),
            "derivation_version": facts.derivation_version,
            "source_files_sha256": facts.source_files_sha256,
        },
    )
    return row


# ------------------------------------------------------------------ token statistics


def _analysis_input(
    view_rows: tuple[Any, ...], train_records: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The manifest's train records, in record-id order, only if the supplied contents are
    exactly them (same ids, each canonical hash equal to the frozen `normalized_sha256`)."""
    train = sorted((r for r in view_rows if r.role == "train"), key=lambda r: r.record_id)
    if not isinstance(train_records, Mapping) or {r.record_id for r in train} != set(train_records):
        raise _fail("token_records_mismatch")
    records: list[dict[str, Any]] = []
    for row in train:
        body = train_records[row.record_id]
        if not isinstance(body, Mapping) or set(body) != {"messages", "metadata"}:
            raise _fail("token_records_mismatch")
        canonical = {
            "schema_version": RECORD_SCHEMA_VERSION,
            "messages": body["messages"],
            "metadata": body["metadata"],
        }
        try:
            digest = _canonical_sha256(canonical)
        except (TypeError, ValueError):
            raise _fail("token_records_mismatch") from None
        if not hmac.compare_digest(digest, str(row.normalized_sha256)):
            raise _fail("token_records_mismatch")
        records.append({"content": {"messages": body["messages"], "metadata": body["metadata"]}})
    if not records:
        raise _fail("token_records_mismatch")
    return records


def record_token_statistics(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    split_manifest_id: uuid.UUID,
    train_records: Mapping[str, Mapping[str, Any]],
    tokenizer: ChatTemplateFastTokenizer,
    tokenizer_revision: str,
    actor: RecordingActor,
    now: Callable[[], datetime] = _now,
) -> AutoTokenStatisticsRow:
    """Run the FTF-0510 analyzer over a locked manifest's train records and store the report."""
    checked_actor = _actor(actor)
    if type(tokenizer) is not ChatTemplateFastTokenizer or tokenizer.exact is not True:
        raise _fail("tokenizer_not_exact")
    if type(tokenizer_revision) is not str or not 0 < len(tokenizer_revision) <= 200:
        raise _fail("invalid_tokenizer_revision")
    try:
        view = load_training_split(
            session, context, project_id=project_id, manifest_id=split_manifest_id
        )
    except SplitManifestError as exc:
        raise _fail(f"split_{exc.code}") from None
    records = _analysis_input(view.rows, train_records)
    try:
        report = analyze_tokenization(
            records, tokenizer=tokenizer, max_sequence_length=_ANALYSIS_LIMIT
        )
        stats = token_statistics_from_report(
            report,
            frozen_manifest_sha256=view.frozen_manifest_sha256,
            tokenizer_revision=tokenizer_revision,
        )
    except (TokenizationAnalysisError, TrainingConfigError):
        raise _fail("token_analysis_failed") from None
    totals = sorted(c.total_token_count for c in report.conversations)
    p50 = totals[min(len(totals), max(1, -(-50 * len(totals) // 100))) - 1]
    columns: dict[str, Any] = {
        "project_id": project_id,
        "frozen_manifest_sha256": view.frozen_manifest_sha256,
        "tokenizer_revision": tokenizer_revision,
        "tokenizer_json_sha256": stats.tokenizer_json_sha256,
        "chat_template_sha256": stats.chat_template_sha256,
        "record_count": stats.record_count,
        "p50_tokens": p50,
        "p95_tokens": stats.p95_tokens,
        "max_tokens": stats.max_tokens,
        "records_over": list(stats.records_over),
        "report_sha256": _canonical_sha256(
            {
                "totals": totals,
                "tokenizer_json_sha256": stats.tokenizer_json_sha256,
                "chat_template_sha256": stats.chat_template_sha256,
                "frozen_manifest_sha256": view.frozen_manifest_sha256,
            }
        ),
    }
    existing = _measured_with(
        _all(
            session,
            context,
            select(AutoTokenStatisticsRow).where(
                AutoTokenStatisticsRow.organization_id == context.organization_id,
                AutoTokenStatisticsRow.split_manifest_id == split_manifest_id,
                AutoTokenStatisticsRow.tokenizer_revision == tokenizer_revision,
            ),
        ),
        stats.tokenizer_json_sha256,
        stats.chat_template_sha256,
    )
    if existing is not None:
        if any(getattr(existing, k) != v for k, v in columns.items()):
            raise _fail("token_statistics_conflict")
        return existing
    row = AutoTokenStatisticsRow(
        organization_id=context.organization_id,
        split_manifest_id=split_manifest_id,
        recorded_by=checked_actor.actor_id,
        recorded_at=now(),
        **columns,
    )
    session.add(row)
    session.flush()
    _audit(
        session,
        context,
        checked_actor,
        "auto_token_statistics.record",
        "auto_token_statistics",
        row.id,
        {
            "split_manifest_id": str(split_manifest_id),
            "record_count": stats.record_count,
            "report_sha256": columns["report_sha256"],
        },
    )
    return row


# ------------------------------------------------------------------ hardware profile


def record_hardware_profile(
    session: Session,
    context: TenantContext,
    *,
    result: HardwareResult,
    worker_id: str,
    actor: RecordingActor,
    now: Callable[[], datetime] = _now,
) -> WorkerHardwareProfileRow:
    """Store one `validate-environment` result for the caller's organization."""
    checked_actor = _actor(actor)
    if not is_hardware_result(result):
        raise _fail("invalid_hardware_profile")
    if type(worker_id) is not str or not 0 < len(worker_id) <= 200 or not worker_id.isprintable():
        raise _fail("invalid_worker_id")
    profile = result.to_dict()
    try:
        rebuilt = hardware_profile_from_dict(profile)
    except (KeyError, TypeError, ValueError):
        raise _fail("invalid_hardware_profile") from None
    if rebuilt != result:
        raise _fail("invalid_hardware_profile")
    recorded_at = now()
    blocked = result.status == "BLOCKED"
    row = WorkerHardwareProfileRow(
        organization_id=context.organization_id,
        worker_id=worker_id,
        status=result.status,
        failed_probe=getattr(result, "failed_probe", None) if blocked else None,
        profile_json=profile,
        profile_sha256=_canonical_sha256(profile),
        recorded_by=checked_actor.actor_id,
        recorded_at=recorded_at,
        expires_at=recorded_at + HARDWARE_PROFILE_TTL,
    )
    session.add(row)
    session.flush()
    _audit(
        session,
        context,
        checked_actor,
        "worker_hardware_profile.record",
        "worker_hardware_profile",
        row.id,
        {"status": result.status, "blocked": blocked, "profile_sha256": row.profile_sha256},
    )
    return row


# ------------------------------------------------------------------ the production provider


class RecordedAutoInputs:
    """The router's production `AutoInputsProvider`: reads the three recorded inputs of the
    caller's own organization in the request's tenant-scoped session."""

    def __init__(
        self, session: Session, context: TenantContext, *, now: Callable[[], datetime] = _now
    ) -> None:
        self._session = session
        self._context = context
        self._now = now

    def auto_inputs(
        self,
        *,
        artifact_id: str,
        weights_digest: str,
        split_manifest_id: str,
        frozen_manifest_sha256: str,
        tokenizer_revision: str,
    ) -> AutoInputs:
        facts_row = self._facts_row(artifact_id, weights_digest)
        model = None if facts_row is None else _model_facts(facts_row)
        tokens = (
            None
            if facts_row is None
            else self._tokens(
                facts_row, split_manifest_id, frozen_manifest_sha256, tokenizer_revision
            )
        )
        return AutoInputs(model=model, hardware=self._hardware(), tokens=tokens)

    def _facts_row(self, artifact_id: str, weights_digest: str) -> AutoModelFactsRow | None:
        try:
            artifact = uuid.UUID(artifact_id)
        except (TypeError, ValueError):
            return None
        org = self._context.organization_id
        row: AutoModelFactsRow | None = _first(
            self._session,
            self._context,
            select(AutoModelFactsRow).where(
                AutoModelFactsRow.organization_id == org,
                AutoModelFactsRow.trainable_artifact_id == artifact,
                AutoModelFactsRow.weights_digest == _SHA_PREFIX + weights_digest,
                AutoModelFactsRow.derivation_version == MODEL_FACTS_DERIVATION_VERSION,
            ),
        )
        return row

    def _tokens(
        self,
        facts: AutoModelFactsRow,
        split_manifest_id: str,
        frozen_manifest_sha256: str,
        tokenizer_revision: str,
    ) -> TokenStatistics | None:
        try:
            manifest = uuid.UUID(split_manifest_id)
        except (TypeError, ValueError):
            return None
        row = _measured_with(
            _all(
                self._session,
                self._context,
                select(AutoTokenStatisticsRow).where(
                    AutoTokenStatisticsRow.organization_id == self._context.organization_id,
                    AutoTokenStatisticsRow.split_manifest_id == manifest,
                    AutoTokenStatisticsRow.frozen_manifest_sha256 == frozen_manifest_sha256,
                    AutoTokenStatisticsRow.tokenizer_revision == tokenizer_revision,
                ),
            ),
            facts.tokenizer_json_sha256,
            facts.chat_template_sha256,
        )
        if row is None:
            return None
        over = row.records_over
        return TokenStatistics(
            frozen_manifest_sha256=row.frozen_manifest_sha256,
            tokenizer_revision=row.tokenizer_revision,
            tokenizer_json_sha256=row.tokenizer_json_sha256,
            chat_template_sha256=row.chat_template_sha256,
            record_count=row.record_count,
            p95_tokens=row.p95_tokens,
            max_tokens=row.max_tokens,
            records_over=tuple(over) if type(over) is list else (),
        )

    def _hardware(self) -> HardwareResult | None:
        row: WorkerHardwareProfileRow | None = _first(
            self._session,
            self._context,
            select(WorkerHardwareProfileRow)
            .where(WorkerHardwareProfileRow.organization_id == self._context.organization_id)
            .order_by(
                WorkerHardwareProfileRow.recorded_at.desc(), WorkerHardwareProfileRow.id.desc()
            )
            .limit(1),
        )
        if row is None or _aware(row.expires_at) <= self._now():
            return None
        try:
            profile = hardware_profile_from_dict(row.profile_json)
        except (KeyError, TypeError, ValueError):
            return None
        return profile if profile.status == row.status else None


def _model_facts(row: AutoModelFactsRow) -> ModelFacts:
    """The engine's `ModelFacts` of one row, carrying the row's own artifact id and bare digest
    (the engine compares both with the request again)."""
    return ModelFacts(
        artifact_id=str(row.trainable_artifact_id),
        weights_digest=row.weights_digest[len(_SHA_PREFIX) :]
        if row.weights_digest.startswith(_SHA_PREFIX)
        else "",
        model_family=row.model_family,
        parameter_count=row.parameter_count,
        max_context_tokens=row.max_context_tokens,
        method_support=tuple(row.method_support),
        quantization_support=tuple(row.quantization_support),
        supports_gradient_checkpointing=row.supports_gradient_checkpointing,
    )
