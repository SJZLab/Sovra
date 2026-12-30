"""FTF-0615-F2-D -- the sweep of encrypted evaluation case artifacts whose run was never recorded.

`job_runner` writes a run's case artifacts (two encrypted objects a case, FTF-0614-P1) and only then
records the run (`record_bridge_run`); a worker that dies between the two, or a record that fails,
leaves objects no case row references. This sweep, for one organization:

1. lists every object under that organization's `evaluation-case-artifacts/` prefix in the
   evaluation bucket (ListObjectsV2, paged);
2. then reads, as that tenant (row-level security), every artifact URI its recorded case rows hold,
   after checking the session really is that tenant's (`app.current_organization_id`): a session
   scoped to another organization would read no rows and make every artifact look unreferenced;
3. deletes an object only when its key is exactly an evaluation case artifact of this organization,
   no case row references any artifact of its run (the run key every artifact of one run carries),
   and the NEWEST artifact of that run was written more than the grace period ago.

The rows are read AFTER the listing, so a run recorded while the sweep runs is seen. The grace
period covers the write-to-record window of `job_runner`: the artifacts are written once the bridge
run has ended, each case's two objects one PUT and one read-back GET each (`S3Client`'s 30 s
timeout: at most 120 s a case), then the run is recorded in one transaction. No code caps the cases
of a run, so the age that counts is the run's newest artifact: a run still writing its artifacts
always has a fresh one, so none of its objects is old enough, however long the suite; after the last
write only `release_connections` and the record transaction remain. Nothing in the run store marks a
run in flight (`evaluation_runs` holds only `completed` and `blocked`, written at record time), so
this is the in-flight guard. `GRACE_FLOOR_SECONDS` (48 h) is the floor; a shorter grace is refused.

Law 17: a listing or database failure deletes nothing and is `blocked` with a typed code; a delete
that fails stops the sweep, `blocked`, with what was deleted before it. The result and the log
carry counts only, never a key.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from workers.evaluation.case_artifact_writer import CaseArtifactStorage

GRACE_FLOOR_SECONDS: Final = 48 * 3600
CODE_STORAGE_UNAVAILABLE: Final = "case_artifact_storage_unavailable"
CODE_STORE_UNAVAILABLE: Final = "evaluation_store_unavailable"
CODE_GRACE_BELOW_FLOOR: Final = "sweep_grace_below_floor"
CODE_TENANT_MISMATCH: Final = "sweep_tenant_mismatch"


class _TenantMismatch(Exception):
    """The session is scoped to another organization (or none): under row-level security it would
    read no rows, and every recorded artifact would look unreferenced."""


_log = logging.getLogger("sovra.evaluation.artifact_sweep")
_UUID: Final = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


@dataclass(frozen=True)
class SweepResult:
    status: str  # "swept" | "blocked"
    code: str | None
    listed: int = 0
    referenced: int = 0
    within_grace: int = 0
    not_an_artifact: int = 0
    deleted: int = 0

    def document(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "code": self.code,
            "listed": self.listed,
            "referenced": self.referenced,
            "within_grace": self.within_grace,
            "not_an_artifact": self.not_an_artifact,
            "deleted": self.deleted,
        }


def artifact_prefix(organization_id: uuid.UUID) -> str:
    from app.evaluation.evaluation_run_store import ARTIFACT_RESOURCE_TYPE

    return f"organizations/{organization_id}/{ARTIFACT_RESOURCE_TYPE}/"


def _artifact_key(organization_id: uuid.UUID) -> re.Pattern[str]:
    """Exactly the keys `write_case_artifact` builds for this organization: its prefix, a case id,
    then `<32-hex run key>.<kind>.json` for one of the artifact kinds."""
    from app.evaluation.evaluation_run_store import ARTIFACT_KINDS

    kinds = "|".join(re.escape(k) for k in ARTIFACT_KINDS)
    return re.compile(
        rf"{re.escape(artifact_prefix(organization_id))}{_UUID}/[0-9a-f]{{32}}\.(?:{kinds})\.json"
    )


def _run_key(key: str) -> str:
    """The run key an artifact's file name starts with (`<run key>.<kind>.json`)."""
    return key.rsplit("/", 1)[1].split(".", 1)[0]


def _newest(times: list[datetime | None]) -> datetime | None:
    """A run's newest write, or None when any of its times is unreadable (never old enough)."""
    return None if any(t is None for t in times) else max(t for t in times if t is not None)


def _last_modified(entry: dict[str, Any]) -> datetime | None:
    text = entry.get("LastModified")
    if not isinstance(text, str) or not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _referenced_uris(
    open_session: Callable[[], AbstractContextManager[Any]], org: uuid.UUID
) -> set[str]:
    from sqlalchemy import or_, select, text

    from app.evaluation.evaluation_run_store import EvaluationCaseResult

    with open_session() as session:
        scoped = session.execute(
            text("SELECT current_setting('app.current_organization_id', true)")
        ).scalar()
        if scoped != str(org):
            raise _TenantMismatch
        rows = session.execute(
            select(EvaluationCaseResult.raw_output_uri, EvaluationCaseResult.tool_trace_uri).where(
                EvaluationCaseResult.organization_id == org,
                or_(
                    EvaluationCaseResult.raw_output_uri.is_not(None),
                    EvaluationCaseResult.tool_trace_uri.is_not(None),
                ),
            )
        ).all()
    return {uri for row in rows for uri in row if uri}


def sweep_orphan_artifacts(
    storage: CaseArtifactStorage,
    open_session: Callable[[], AbstractContextManager[Any]],
    organization_id: uuid.UUID,
    *,
    grace_seconds: int = GRACE_FLOOR_SECONDS,
    now: datetime | None = None,
    client: Any = None,
) -> SweepResult:
    """One sweep of one organization's unrecorded case artifacts (see the module docstring)."""
    if type(grace_seconds) is not int or grace_seconds < GRACE_FLOOR_SECONDS:
        return SweepResult("blocked", CODE_GRACE_BELOW_FLOOR)
    from app.services.storage_semantics_client import S3Error

    s3 = client if client is not None else storage.client()
    prefix = artifact_prefix(organization_id)
    listed: list[dict[str, Any]] = []
    token = ""
    try:
        while True:
            page, following = s3.list_objects_page(storage.bucket, prefix=prefix, token=token)
            listed.extend(page)
            if following is None:
                break
            token = following
    except (S3Error, OSError):
        _log.warning("evaluation artifact sweep: listing failed; nothing deleted")
        return SweepResult("blocked", CODE_STORAGE_UNAVAILABLE)
    try:
        referenced = _referenced_uris(open_session, organization_id)
    except _TenantMismatch:
        _log.warning("evaluation artifact sweep: the session is not this tenant's; nothing deleted")
        return SweepResult("blocked", CODE_TENANT_MISMATCH, listed=len(listed))
    except Exception:  # noqa: BLE001 -- any store failure deletes nothing (Law 17)
        _log.warning("evaluation artifact sweep: case rows unreadable; nothing deleted")
        return SweepResult("blocked", CODE_STORE_UNAVAILABLE, listed=len(listed))
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=grace_seconds)
    pattern = _artifact_key(organization_id)
    # A run's artifacts all carry its run key; the run is recorded right after the last of them
    # is written. So a group is judged by its NEWEST object (a run still writing is fresh however
    # many cases it has), and a group any recorded row references is kept whole.
    groups: dict[str, list[datetime | None]] = {}
    recorded_groups: set[str] = set()
    for entry in listed:
        key = entry.get("Key")
        if isinstance(key, str) and pattern.fullmatch(key):
            groups.setdefault(_run_key(key), []).append(_last_modified(entry))
            if f"s3://{storage.bucket}/{key}" in referenced:
                recorded_groups.add(_run_key(key))
    newest = dict(zip(groups, map(_newest, groups.values()), strict=True))
    counts = {"referenced": 0, "within_grace": 0, "not_an_artifact": 0, "deleted": 0}
    for entry in listed:
        key = entry.get("Key")
        if not isinstance(key, str) or not pattern.fullmatch(key):
            counts["not_an_artifact"] += 1
            continue
        if _run_key(key) in recorded_groups:
            counts["referenced"] += 1
            continue
        written = newest[_run_key(key)]
        if written is None or written > cutoff:
            counts["within_grace"] += 1  # an unreadable time is never old enough
            continue
        try:
            s3.delete_object(storage.bucket, key)
        except (S3Error, OSError):
            _log.warning(
                "evaluation artifact sweep: a delete failed after %d deletions", counts["deleted"]
            )
            return SweepResult("blocked", CODE_STORAGE_UNAVAILABLE, listed=len(listed), **counts)
        counts["deleted"] += 1
    _log.info(
        "evaluation artifact sweep: listed %d referenced %d within-grace %d other %d deleted %d",
        len(listed),
        counts["referenced"],
        counts["within_grace"],
        counts["not_an_artifact"],
        counts["deleted"],
    )
    return SweepResult("swept", None, listed=len(listed), **counts)
