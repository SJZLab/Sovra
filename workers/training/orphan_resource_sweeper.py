"""Orphan-resource sweeper (FTF-0809; Sections 18-20, 41-43, 70.2-70.4, 77, 81; AF-19).

Section 70.3: "Orphan sweeper runs independently every 60s, reconciles resources tagged with
organization/job/owner/release identity, and terminates only Factory-owned resources with valid
cleanup authority. Unknown termination persists an alert and pending charges until resolved. Do
not kill an organization's unrelated GPU because a name matches a prefix."

`sweep_once` is one pass over one tenant scope: one organization, one project, one namespace of
one cluster (the `byoc_kubernetes` provider of FTF-0804 is bound to exactly that). It is
independent of any job's own cancellation: nobody asks it about a resource; it reads the cluster.

Ownership is decided by three things together, never by a name:

1. the Job carries this organization's AND project's labels (an exact label selector, re-checked
   on what came back) and its FTF-0804 signed identity verifies with the provider's key for
   exactly this organization, project and lease;
2. the durable lease the signed identity names (FTF-0803 `compute_device_leases`, whose record id
   is inside the signature) is that Job's lease, and it is the newest lease of that Job;
3. that lease's `scope_digest` (migration 0054, FTF-0808-P2-F1) equals the live scope, sha256 of
   `byoc_kubernetes`, the cluster's kube-system namespace UID and the namespace.

Each Job is classified:

- `in_use`: owned, lease active. Untouched.
- orphan: owned, lease released, yet the Job still exists. Only these are terminated, through
  FTF-0808's `terminate_and_verify` (write-ahead durable record, verified delete, read-back,
  `RECONCILIATION_REQUIRED` with an open pending charge and one alert when it cannot be shown
  gone). The outcome is `orphan_cleared` or `orphan_unresolved`.
- `unowned`: no lease label, no valid signature (unsigned, another key, another tenant's or
  lease's claims). Never touched, whatever its name.
- `lease_record_missing`, `scope_mismatch`, `scope_unverified` (a lease written before 0054),
  `lease_superseded` (a newer lease of the Job exists): signed but without cleanup authority here.
  Never touched; `lease_record_missing` alerts (a signed Factory Job with no lease row).
- `cleared_but_present`: the durable record already says CLEARED, yet the Job is here. Never
  touched again by a replayed record; alerts.

Lost credentials are not a silent skip (negative acceptance): a missing identity key, a credential
the API server rejects (401/403), an unreadable cluster, a lease store or a reconciliation store
that cannot be read each make the pass `BLOCKED` with one content-free `sweeper_alert`. If the
alert itself cannot be delivered the result says so (`alert_delivered` false). An unknown result
is never "nothing to sweep" (Law 17).

The module owns the pass; it does not own the provider (FTF-0804), the lease store (FTF-0803), the
reconciliation record (FTF-0808) or the alert transport: they are injected ports, none with a
default. The live caller is `python -m workers.training byoc-kubernetes sweep` (one pass, or
`--every 60 --passes N`). An active lease with no Job is only counted (`lease_without_resource` is
not reported here): `provision` acquires the lease before it creates the Job, and a lease costs
nothing without its Job.

Spec path refinement: the plan names `services/workflow-worker/activities/`; that tree does not
exist and FTF-0808's activity lives in `workers/training/`, so this module does too.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal, Protocol

from workers.training import verified_termination as vt
from workers.training.local_nvidia_provider import LeaseStoreRefused

__all__ = [
    "ALERT_CODES",
    "BLOCKED",
    "CLASSES",
    "SWEPT",
    "SweepAlert",
    "SweepAlertSink",
    "SweepFinding",
    "SweepResult",
    "SweepScope",
    "sweep_once",
]

# Section 70.3: the sweeper runs every 60s by default; the CLI bounds the cadence and the passes.
DEFAULT_EVERY_SECONDS: Final = 60.0
MIN_EVERY_SECONDS: Final = 10.0
MAX_EVERY_SECONDS: Final = 3600.0
MAX_PASSES: Final = 100_000

SWEPT: Final = "SWEPT"
BLOCKED: Final = "BLOCKED"
PROVIDER: Final = "byoc_kubernetes"

CLASSES: Final = (
    "in_use",
    "orphan_cleared",
    "orphan_unresolved",
    "unowned",
    "lease_record_missing",
    "lease_superseded",
    "scope_mismatch",
    "scope_unverified",
    "cleared_but_present",
)

# Closed alert codes (packages/security/content_free_telemetry.SWEEPER_ALERT_CODES).
ALERT_CODES: Final = (
    "credentials_lost",
    "cluster_unreachable",
    "identity_key_not_configured",
    "inventory_unreadable",
    "lease_store_unavailable",
    "reconciliation_store_unavailable",
    "lease_record_missing",
    "cleared_resource_present",
    "orphan_termination_refused",
)

# The provider's BLOCKED code for an unreadable inventory -> the alert it raises.
_INVENTORY_ALERTS: Final[Mapping[str, str]] = {
    "cluster_permission_denied": "credentials_lost",
    "cluster_unreachable": "cluster_unreachable",
    "identity_key_not_configured": "identity_key_not_configured",
}
_LEASE_NOT_FOUND: Final = frozenset({"lease_not_found", "invalid_request"})


@dataclass(frozen=True)
class SweepScope:
    organization_id: str
    project_id: str
    request_id: str


@dataclass(frozen=True)
class SweepFinding:
    """One Job the pass saw: its lease id (None when it carries none) and its class."""

    lease_id: str | None
    classification: str
    code: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"lease_id": self.lease_id, "classification": self.classification, "code": self.code}


@dataclass(frozen=True)
class SweepAlert:
    organization_id: str
    project_id: str
    request_id: str
    code: str
    lease_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "request_id": self.request_id,
            "provider": PROVIDER,
            "code": self.code,
        }
        if self.lease_id is not None:
            out["lease_id"] = self.lease_id
        return out


class SweepAlertSink(Protocol):
    async def raise_alert(self, alert: SweepAlert) -> None: ...


@dataclass(frozen=True)
class SweepResult:
    status: Literal["SWEPT", "BLOCKED"]
    code: str
    findings: tuple[SweepFinding, ...] = ()
    alerts: tuple[str, ...] = ()
    alerts_undelivered: int = 0
    terminations: tuple[Mapping[str, object], ...] = field(default_factory=tuple)

    @property
    def needs_attention(self) -> bool:
        """Anything an operator must look at: a BLOCKED pass, an alert, an unresolved orphan."""
        return (
            self.status == BLOCKED
            or bool(self.alerts)
            or any(f.classification == "orphan_unresolved" for f in self.findings)
        )

    def counts(self) -> dict[str, int]:
        return {c: sum(f.classification == c for f in self.findings) for c in CLASSES}

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "code": self.code,
            "provider": PROVIDER,
            "counts": self.counts(),
            "findings": [f.to_dict() for f in self.findings],
            "alerts": list(self.alerts),
            "alerts_undelivered": self.alerts_undelivered,
            "terminations": [dict(t) for t in self.terminations],
        }


class _Job(Protocol):
    lease_id: str | None
    lease_record_id: str | None
    signed: bool


class SweepCluster(Protocol):
    """The FTF-0804 provider's sweep surface."""

    def sweep_inventory_now(self) -> object: ...


class SweepLeases(Protocol):
    """The FTF-0803 job-lease store (FTF-0808-P2-F1 `find`), bound to one organization."""

    def get(self, lease_record_id: uuid.UUID) -> object: ...

    def find(self, resource_id: str) -> object: ...


_discard: Callable[[Mapping[str, object]], None] = lambda _event: None  # noqa: E731


async def sweep_once(
    scope: SweepScope,
    *,
    cluster: SweepCluster,
    leases: SweepLeases | None,
    port: vt.ProviderPort,
    reconciliation_store: Callable[[str], vt.ReconciliationStore | None],
    alerts: SweepAlertSink,
    termination_alerts: vt.AlertSink,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    on_event: Callable[[Mapping[str, object]], None] = _discard,
) -> SweepResult:
    """One sweep pass. `reconciliation_store(live_scope)` builds FTF-0808's durable store bound to
    the scope this pass read from the cluster (a record of another scope is then refused)."""
    raised: list[str] = []
    undelivered = 0

    async def alert(code: str, lease_id: str | None = None) -> None:
        nonlocal undelivered
        raised.append(code)
        try:
            await alerts.raise_alert(
                SweepAlert(
                    organization_id=scope.organization_id,
                    project_id=scope.project_id,
                    request_id=scope.request_id,
                    code=code,
                    lease_id=lease_id,
                )
            )
        except Exception:  # noqa: BLE001 -- reported in the result, never hidden
            undelivered += 1

    def emit(name: str, lease_id: str | None, code: str) -> None:
        try:
            on_event(
                {"event": name, "request_id": scope.request_id, "lease_id": lease_id, "code": code}
            )
        except Exception:  # noqa: BLE001 -- a failing event sink never changes a result
            return

    async def blocked(code: str, findings: tuple[SweepFinding, ...] = ()) -> SweepResult:
        await alert(code)
        emit("sweep_blocked", None, code)
        return SweepResult(
            status=BLOCKED,
            code=code,
            findings=findings,
            alerts=tuple(raised),
            alerts_undelivered=undelivered,
            terminations=tuple(terminations),
        )

    terminations: list[Mapping[str, object]] = []
    if leases is None:
        # No lease store (no database credentials): no Job's authority can be read. Alert, even
        # when the cluster would have shown nothing to sweep.
        return await blocked("lease_store_unavailable")
    try:
        inventory = await asyncio.to_thread(cluster.sweep_inventory_now)
    except Exception:  # noqa: BLE001 -- an inventory that could not be read is never empty
        return await blocked("inventory_unreadable")
    if not _is_inventory(inventory):
        code = getattr(inventory, "code", None)
        return await blocked(_INVENTORY_ALERTS.get(str(code), "inventory_unreadable"))
    live: str = inventory.scope  # type: ignore[attr-defined]
    jobs: tuple[_Job, ...] = inventory.jobs  # type: ignore[attr-defined]

    findings: list[SweepFinding] = []
    store: vt.ReconciliationStore | None = None
    for job in jobs:
        if not job.signed or job.lease_id is None or job.lease_record_id is None:
            findings.append(SweepFinding(job.lease_id, "unowned"))
            continue
        # Read and acted on in one step: the lease is read right before its Job is deleted.
        authority = await asyncio.to_thread(
            _cleanup_authority, leases, job.lease_id, job.lease_record_id, live
        )
        if authority == "unknown":
            return await blocked("lease_store_unavailable", tuple(findings))
        if authority == "lease_record_missing":
            await alert("lease_record_missing", job.lease_id)
        if authority != "orphan":
            findings.append(SweepFinding(job.lease_id, authority))
            continue
        if store is None:
            try:
                store = reconciliation_store(live)
            except Exception:  # noqa: BLE001 -- no record means nothing is terminated
                store = None
            if store is None:
                return await blocked("reconciliation_store_unavailable", tuple(findings))
        findings.append(
            await _terminate_orphan(
                scope,
                job.lease_id,
                port,
                store,
                termination_alerts,
                sleep,
                monotonic,
                on_event,
                alert,
                terminations,
            )
        )
    for finding in findings:
        emit("sweep_finding", finding.lease_id, finding.classification)
    return SweepResult(
        status=SWEPT,
        code="swept",
        findings=tuple(findings),
        alerts=tuple(raised),
        alerts_undelivered=undelivered,
        terminations=tuple(terminations),
    )


async def _terminate_orphan(
    scope: SweepScope,
    lease_id: str,
    port: vt.ProviderPort,
    store: vt.ReconciliationStore,
    termination_alerts: vt.AlertSink,
    sleep: Callable[[float], Awaitable[None]],
    monotonic: Callable[[], float],
    on_event: Callable[[Mapping[str, object]], None],
    alert: Callable[[str, str | None], Awaitable[None]],
    terminations: list[Mapping[str, object]],
) -> SweepFinding:
    """FTF-0808's verified termination of one orphan, and the class its outcome gives."""
    request = vt.TerminationRequest(
        organization_id=scope.organization_id,
        project_id=scope.project_id,
        job_id=lease_id,
        lease_id=lease_id,
        provider=PROVIDER,
        request_id=f"sweep-{uuid.uuid4()}",
    )
    result = await vt.terminate_and_verify(
        request,
        provider=port,
        store=store,
        alerts=termination_alerts,
        sleep=sleep,
        monotonic=monotonic,
        on_event=on_event,
    )
    terminations.append(result.to_dict())
    if result.status == vt.CLEARED and result.replayed:
        # The record says gone, the cluster shows the Job: never believed, never re-driven.
        await alert("cleared_resource_present", lease_id)
        return SweepFinding(lease_id, "cleared_but_present", "replayed_cleared")
    if result.status == vt.CLEARED:
        return SweepFinding(lease_id, "orphan_cleared", result.code)
    if result.status == vt.RECONCILIATION_REQUIRED:
        # terminate_and_verify persisted the record and raised its own reconciliation alert.
        return SweepFinding(lease_id, "orphan_unresolved", result.code)
    code = (
        "reconciliation_store_unavailable"
        if result.code == "reconciliation_store_unavailable"
        else "orphan_termination_refused"
    )
    await alert(code, lease_id)
    return SweepFinding(lease_id, "orphan_unresolved", result.code)


def _is_inventory(value: object) -> bool:
    scope = getattr(value, "scope", None)
    jobs = getattr(value, "jobs", None)
    return isinstance(scope, str) and len(scope) == 64 and isinstance(jobs, tuple)


def _lease_fields(row: object) -> tuple[object, object, object, object] | None:
    fields = tuple(
        getattr(row, name, None)
        for name in ("lease_record_id", "resource_id", "state", "scope_digest")
    )
    if not all(isinstance(f, str) for f in fields[:3]):
        return None
    return fields  # type: ignore[return-value]


def _cleanup_authority(leases: SweepLeases, lease_id: str, record_id: str, live: str) -> str:
    """How the durable lease the Job's signature names relates to this pass: `orphan` (cleanup
    authority: that lease is this Job's, it is the Job's NEWEST lease, released, and written for
    exactly this scope), `in_use`, a class that leaves the Job untouched, or `unknown` (the store
    could not be read)."""
    try:
        signed_row = leases.get(uuid.UUID(record_id))
    except LeaseStoreRefused as refused:
        if refused.code in _LEASE_NOT_FOUND:
            return "lease_record_missing"
        return "unknown"
    except ValueError:
        return "lease_record_missing"
    except Exception:  # noqa: BLE001
        return "unknown"
    signed = _lease_fields(signed_row)
    if signed is None:
        return "unknown"
    if signed[:2] != (record_id, lease_id):
        # The signature names a lease of another Job: no authority from it.
        return "lease_record_missing"
    try:
        newest_row = leases.find(lease_id)
    except Exception:  # noqa: BLE001
        return "unknown"
    newest = _lease_fields(newest_row)
    if newest is None:
        return "unknown"
    row_record, resource, state, digest = newest
    if (row_record, resource) != (record_id, lease_id):
        # A newer lease holds the Job (a holder replayed onto it): the signed one is history.
        return "lease_superseded"
    if digest is None:
        return "scope_unverified"
    if (digest,) != (live,):
        return "scope_mismatch"
    if (state,) == ("active",):
        return "in_use"
    return "orphan" if (state,) == ("released",) else "unknown"
