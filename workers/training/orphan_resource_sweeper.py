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

Which scopes a pass visits is not named by a human (Control-plane ruling, option C):
`sweep_clusters` reads each configured cluster (the deployment's kube contexts) and visits every
namespace that FTF-0804's organization AND project labels bind; each scope runs `sweep_once` with
that organization's own tenant-scoped lease and reconciliation stores (no cross-tenant read). A
namespace label can only point a pass at an organization; ownership is still the signature, the
lease and the scope digest. An org-labelled namespace without a valid binding, a Factory Job in an
unbound namespace and a Job whose labels conflict with its namespace are alerted, never touched.
Coverage limit: a lease whose namespace no longer exists in any configured cluster is not found
from the cluster side; within each visited organization an active lease whose digest matches no
live scope is reported and alerted (`lease_scope_unknown`), never cleared here (it may live in a
cluster this deployment does not list). Active leases of this scope with no Job: two consecutive
passes plus `LEASE_GRACE_SECONDS`; unfinished records of this scope are worked each pass.

The module owns the pass; it does not own the provider (FTF-0804), the lease store (FTF-0803), the
reconciliation record (FTF-0808) or the alert transport: they are injected ports, none with a
default. The live caller is `python -m workers.training byoc-kubernetes sweep --context ...`
(or SOVRA_SWEEP_CONTEXTS; one pass, or `--every 60 --passes N`, the absent-lease memory held
across the passes of one run).

Spec path refinement: the plan names `services/workflow-worker/activities/`; that tree does not
exist and FTF-0808's activity lives in `workers/training/`, so this module does too.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol, cast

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
# FTF-0809-P3-F1: a local pass that ran but left unresolved work (an orphan it could not clear):
# not BLOCKED (the sweeper works), not healthy (an operator must reconcile).
ATTENTION: Final = "ATTENTION"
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
    "lease_without_resource",
    "stale_lease_cleared",
    # FTF-0809-P2 (local_nvidia): a never-beaten lease whose claim lost (a beat won, it is no
    # longer past its window or it was released meanwhile), and one claimed and cleared.
    "claim_lost",
    "unbeaten_cleared",
    # FTF-0809-P3-F1: an unfinished local record (TERMINATING / RECONCILIATION_REQUIRED) cleared
    # by the pass's re-drive.
    "record_cleared",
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
    "lease_scope_unverified",
    "cluster_contexts_not_configured",
    "namespace_binding_invalid",
    "unbound_factory_jobs",
    "namespace_binding_conflict",
    "lease_scope_unknown",
    "context_not_bound",
    "scope_org_not_bound",
    "unsigned_job_claims_lease",
    "organizations_not_configured",
    "unattributed_gpu_process",
    "pass_overrun",
)

# A signed Job's class that also raises an alert (and which alert).
_ALERTING_CLASSES: Final[Mapping[str, str]] = {
    "lease_record_missing": "lease_record_missing",
    "scope_unverified": "lease_scope_unverified",
}
# Section 70.3 provision race: a lease younger than this with no Job is never touched.
LEASE_GRACE_SECONDS: Final = 600.0
# Marks an organization whose lease store has not been built yet in this pass.
_UNSET: Final = object()
MAX_ACTIVE_LEASES: Final = 500
MAX_OPEN_RECORDS: Final = 500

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
    # FTF-0808's attempts per termination (the CLI may only lower it).
    max_attempts: int = vt.DEFAULT_MAX_ATTEMPTS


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
    """One content-free alert. A cluster-level alert (lost credentials, an unbound namespace)
    names no organization or project: there is none to name."""

    organization_id: str | None
    project_id: str | None
    request_id: str
    code: str
    lease_id: str | None = None
    provider: str = PROVIDER
    # FTF-0809-P3: the device of an `unattributed_gpu_process` alert (a GPU UUID).
    device_uuid: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"request_id": self.request_id, "provider": self.provider}
        for name, value in (
            ("organization_id", self.organization_id),
            ("project_id", self.project_id),
        ):
            if value is not None:
                out[name] = value
        out["code"] = self.code
        if self.lease_id is not None:
            out["lease_id"] = self.lease_id
        if self.device_uuid is not None:
            out["device_uuid"] = self.device_uuid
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
    # Active leases of this scope with no Job this pass: the next pass's `previously_absent`.
    absent_leases: frozenset[str] = frozenset()
    provider: str = PROVIDER

    @property
    def needs_attention(self) -> bool:
        """Anything an operator must look at: a BLOCKED pass, an alert, an unresolved orphan."""
        return (
            (self.status,) == (BLOCKED,)
            or bool(self.alerts)
            or any((f.classification,) == ("orphan_unresolved",) for f in self.findings)
        )

    def counts(self) -> dict[str, int]:
        return {c: sum((f.classification,) == (c,) for f in self.findings) for c in CLASSES}

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "code": self.code,
            "provider": self.provider,
            "counts": self.counts(),
            "findings": [f.to_dict() for f in self.findings],
            "alerts": list(self.alerts),
            "alerts_undelivered": self.alerts_undelivered,
            "terminations": [dict(t) for t in self.terminations],
            "absent_leases": sorted(self.absent_leases),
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

    def list_active(self) -> object: ...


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
    previously_absent: frozenset[str] = frozenset(),
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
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
    try:
        store = reconciliation_store(live)
    except Exception:  # noqa: BLE001 -- no record means nothing is terminated
        store = None
    if store is None:
        return await blocked("reconciliation_store_unavailable")

    async def terminate(
        job_id: str,
        lease_id: str,
        cleared: str,
        guard: vt.ProviderPort,
        job_name: str | None = None,
    ) -> SweepFinding:
        return await _terminate(
            scope,
            job_id,
            lease_id,
            cleared,
            guard,
            store,
            termination_alerts,
            sleep,
            monotonic,
            on_event,
            alert,
            terminations,
            job_name,
        )

    findings: list[SweepFinding] = []
    # Every lease id a listed Job carries, signed or not: such a lease is never "without its Job".
    present = {job.lease_id for job in jobs if job.lease_id is not None}
    # Lease ids an UNSIGNED Job carries: the lease is still skipped below (never released while
    # a Job claims it), but never silently -- `unsigned_job_claims_lease` alerts it.
    unsigned = {job.lease_id for job in jobs if job.lease_id is not None and not job.signed}
    for job in jobs:
        if not job.signed or job.lease_id is None or job.lease_record_id is None:
            findings.append(SweepFinding(job.lease_id, "unowned"))
            continue
        # Read and acted on in one step: the lease is read right before its Job is deleted.
        authority = await asyncio.to_thread(
            _cleanup_authority, leases, job.lease_id, job.lease_record_id, live
        )
        if (authority,) == ("unknown",):
            return await blocked("lease_store_unavailable", tuple(findings))
        alerting = _ALERTING_CLASSES.get(authority)
        if alerting is not None:
            await alert(alerting, job.lease_id)
        if (authority,) != ("orphan",):
            findings.append(SweepFinding(job.lease_id, authority))
            continue
        guard = _AuthorityGuard(port, leases, job.lease_record_id, live)
        name = getattr(job, "job_name", None)
        findings.append(await terminate(job.lease_id, job.lease_id, "orphan_cleared", guard, name))

    # Active leases of THIS scope whose Job is gone (Section 70.3: a lease still charged and
    # reserved with nothing running). Seen absent on two consecutive passes and older than the
    # grace period -> FTF-0808's verified path releases it; younger, or seen once: reported only
    # (`provision` acquires the lease before it creates the Job).
    try:
        active = await asyncio.to_thread(leases.list_active)
    except Exception:  # noqa: BLE001
        return await blocked("lease_store_unavailable", tuple(findings))
    if not isinstance(active, list) or len(active) > MAX_ACTIVE_LEASES:
        return await blocked("lease_store_unavailable", tuple(findings))
    absent_now: set[str] = set()
    reference = now()
    for row in active:
        fields = _lease_fields(row)
        if fields is None:
            return await blocked("lease_store_unavailable", tuple(findings))
        _record_id, resource, _state, digest = fields
        lease_id = str(resource)
        if unsigned.issuperset((lease_id,)):
            await alert("unsigned_job_claims_lease", lease_id)
        if present.issuperset((lease_id,)):
            continue  # its Job is listed: judged above
        if digest is None:
            await alert("lease_scope_unverified", lease_id)
            findings.append(SweepFinding(lease_id, "scope_unverified"))
            continue
        if (digest,) != (live,):
            continue  # another cluster's or namespace's lease: that scope's pass judges it
        acquired = getattr(row, "acquired_at", None)
        old = (
            isinstance(acquired, datetime)
            and acquired.tzinfo is not None
            and (reference - acquired).total_seconds() >= LEASE_GRACE_SECONDS
        )
        if not old or previously_absent.isdisjoint((lease_id,)):
            absent_now.add(lease_id)
            findings.append(SweepFinding(lease_id, "lease_without_resource"))
            continue
        findings.append(
            await terminate(lease_id, lease_id, "stale_lease_cleared", _NoDeleteGuard(port))
        )

    # Unfinished records of this scope and project (a pass that died between delete and verify,
    # an earlier RECONCILIATION_REQUIRED) whose Job is no longer listed: worked to the end here.
    handled = {f.lease_id for f in findings}
    try:
        # FTF-0808's port has no listing; a store without one cannot be swept (AttributeError).
        open_records = await getattr(store, "list_open")(PROVIDER)  # noqa: B009
    except Exception:  # noqa: BLE001
        return await blocked("reconciliation_store_unavailable", tuple(findings))
    if not isinstance(open_records, list) or len(open_records) > MAX_OPEN_RECORDS:
        return await blocked("reconciliation_store_unavailable", tuple(findings))
    for record in open_records:
        if not isinstance(record, vt.ReconciliationRecord):
            return await blocked("reconciliation_store_unavailable", tuple(findings))
        if (record.organization_id, record.project_id, record.provider) != (
            scope.organization_id,
            scope.project_id,
            PROVIDER,
        ):
            continue
        if not ({record.lease_id} - present - handled):
            continue
        findings.append(
            await terminate(record.job_id, record.lease_id, "orphan_cleared", _NoDeleteGuard(port))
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
        absent_leases=frozenset(absent_now),
    )


async def _terminate(
    scope: SweepScope,
    job_id: str,
    lease_id: str,
    cleared: str,
    port: vt.ProviderPort,
    store: vt.ReconciliationStore,
    termination_alerts: vt.AlertSink,
    sleep: Callable[[float], Awaitable[None]],
    monotonic: Callable[[], float],
    on_event: Callable[[Mapping[str, object]], None],
    alert: Callable[[str, str | None], Awaitable[None]],
    terminations: list[Mapping[str, object]],
    job_name: str | None = None,
) -> SweepFinding:
    """FTF-0808's verified termination of one resource, and the class its outcome gives.

    FTF-0808-F2: when the lease's own record replays CLEARED yet its Job is listed, a provision
    that created the Job again and could not verify its own cleanup has left ONE open record under
    the distinct key `org/<Job name>/<lease>`. That record is worked here, with the same guard,
    until CLEARED; never a third key (the recursion passes no name)."""
    request = vt.TerminationRequest(
        organization_id=scope.organization_id,
        project_id=scope.project_id,
        job_id=job_id,
        lease_id=lease_id,
        provider=PROVIDER,
        request_id=f"sweep-{uuid.uuid4()}",
        max_attempts=scope.max_attempts,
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
        if job_name is not None and await _distinct_open(store, scope, job_name, lease_id):
            return await _terminate(
                scope,
                job_name,
                lease_id,
                cleared,
                port,
                store,
                termination_alerts,
                sleep,
                monotonic,
                on_event,
                alert,
                terminations,
            )
        # The record says gone, the cluster shows the Job: never believed, never re-driven.
        await alert("cleared_resource_present", lease_id)
        return SweepFinding(lease_id, "cleared_but_present", "replayed_cleared")
    if result.status == vt.CLEARED:
        return SweepFinding(lease_id, cleared, result.code)
    if result.status == vt.RECONCILIATION_REQUIRED:
        # terminate_and_verify persisted the record and raised its own reconciliation alert.
        return SweepFinding(lease_id, "orphan_unresolved", result.code)
    code = (
        "reconciliation_store_unavailable"
        if (result.code,) == ("reconciliation_store_unavailable",)
        else "orphan_termination_refused"
    )
    await alert(code, lease_id)
    return SweepFinding(lease_id, "orphan_unresolved", result.code)


async def _distinct_open(
    store: vt.ReconciliationStore, scope: SweepScope, job_name: str, lease_id: str
) -> bool:
    """FTF-0808-F2: whether the provision's distinct-key record of this Job and lease is open.
    Unreadable is not open: the Job then stays `cleared_but_present`, alerted, never deleted."""
    try:
        record = await store.read(f"{scope.organization_id}/{job_name}/{lease_id}")
    except Exception:  # noqa: BLE001
        return False
    return (
        isinstance(record, vt.ReconciliationRecord)
        and record.state != vt.CLEARED
        and (record.project_id, record.provider) == (scope.project_id, PROVIDER)
    )


class _AuthorityGuard:
    """FTF-0808's provider port for ONE classified orphan, with its cleanup authority re-read
    right before EVERY terminate attempt (terminate_and_verify retries with back-off): the Job's
    newest lease must still be the released record the signature names, in this scope. A holder
    that re-adopted the Job in between (a newer, active lease) keeps it: the attempt is refused
    (a non-transient refusal) and nothing is deleted."""

    def __init__(
        self, port: vt.ProviderPort, leases: SweepLeases, record_id: str, live: str
    ) -> None:
        self._port, self._leases, self._record_id, self._live = port, leases, record_id, live

    def bound(self, request: vt.TerminationRequest) -> _AuthorityGuard:
        # FTF-0802-F1: the wrapped port is bound to the request's fencing epoch too.
        return _AuthorityGuard(
            vt.bind_port(self._port, request), self._leases, self._record_id, self._live
        )

    async def terminate(self, lease_id: str) -> vt.TerminationOutcome:
        authority = await asyncio.to_thread(
            _cleanup_authority, self._leases, lease_id, self._record_id, self._live
        )
        if (authority,) != ("orphan",):
            # Refused, not transient: verified termination stops and records it unresolved.
            return vt.TerminationOutcome(kind=vt.OutcomeKind.REFUSED)
        return await self._port.terminate(lease_id)

    async def inventory(self, lease_id: str) -> vt.Inventory:
        return await self._port.inventory(lease_id)


class _NoDeleteGuard:
    """FTF-0808's provider port for a resource whose Job this pass did NOT list (an active lease
    left without its Job, an unfinished record): it never deletes. A terminate attempt answers
    "not found" when the cluster shows no such Job (verified termination then believes it only
    with an absent read-back: the provider releases the lease only in its own scope with nothing
    of the Job left), and refuses (non-transient) when a Job appeared meanwhile."""

    def __init__(self, port: vt.ProviderPort) -> None:
        self._port = port

    async def terminate(self, lease_id: str) -> vt.TerminationOutcome:
        reading = await self._port.inventory(lease_id)
        if reading.kind is vt.InventoryKind.PRESENT:
            return vt.TerminationOutcome(kind=vt.OutcomeKind.REFUSED)
        return vt.TerminationOutcome(kind=vt.OutcomeKind.REFUSED, code="job_not_found")

    async def inventory(self, lease_id: str) -> vt.Inventory:
        return await self._port.inventory(lease_id)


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
        if _LEASE_NOT_FOUND.issuperset((refused.code,)):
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
    if (resource,) != (lease_id,):
        return "unknown"  # the store answered for another Job: never authority
    if (row_record,) != (record_id,) and (state,) != ("released",):
        # A newer lease holds the Job (a holder replayed onto it): the signed one is history.
        return "lease_superseded"
    # The signed lease is the newest, or every lease of this Job is released (a re-adoption that
    # lost the race to a release gave its new lease back, FTF-0809-P2a): judged by the newest.
    if digest is None:
        return "scope_unverified"
    if (digest,) != (live,):
        return "scope_mismatch"
    if (state,) == ("active",):
        return "in_use"
    return "orphan" if (state,) == ("released",) else "unknown"


# --- Cluster-level sweep (Control-plane ruling, option C: enumerate from the live clusters) -----


@dataclass(frozen=True)
class ScopeOutcome:
    """One visited scope: the cluster's position in the configured list, the binding and the
    pass. The scope digest, never the namespace name, identifies where it ran."""

    cluster: int
    organization_id: str
    project_id: str
    scope_digest: str
    result: SweepResult

    def to_dict(self) -> dict[str, object]:
        return {
            "cluster": self.cluster,
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "scope_digest": self.scope_digest,
            **self.result.to_dict(),
        }


@dataclass(frozen=True)
class ClusterSweepResult:
    scopes: tuple[ScopeOutcome, ...]
    blocked_clusters: int
    alerts: tuple[str, ...]
    alerts_undelivered: int
    # Active leases of a visited organization whose scope matches no live scope of any configured
    # cluster: reported and alerted (reconciliation required), never cleared here.
    unknown_scope_leases: tuple[str, ...]
    # Namespaces whose organization label names an organization the deployment did not bind to
    # that kube context: never passed to that organization's stores (Control-plane ruling).
    unbound_org_scopes: int = 0
    # Leases absent on this pass per (organization, scope digest): the next pass's memory.
    absent: Mapping[str, frozenset[str]] = field(default_factory=dict)

    @property
    def needs_attention(self) -> bool:
        return (
            bool(self.blocked_clusters)
            or bool(self.alerts)
            or bool(self.unknown_scope_leases)
            or bool(self.unbound_org_scopes)
            or any(s.result.needs_attention for s in self.scopes)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "BLOCKED" if self.blocked_clusters else SWEPT,
            "provider": PROVIDER,
            "scopes": [s.to_dict() for s in self.scopes],
            "blocked_clusters": self.blocked_clusters,
            "alerts": list(self.alerts),
            "alerts_undelivered": self.alerts_undelivered,
            "unknown_scope_leases": list(self.unknown_scope_leases),
            "unbound_org_scopes": self.unbound_org_scopes,
        }


class ClusterTarget(Protocol):
    """One configured cluster: the organizations the deployment bound to it, its scopes, and a
    provider bound to one scope of it."""

    @property
    def organizations(self) -> frozenset[str]: ...

    def discover(self) -> object: ...

    def provider_for(self, binding: object, leases: SweepLeases | None) -> object: ...


async def sweep_clusters(
    clusters: tuple[ClusterTarget, ...],
    *,
    request_id: str,
    leases_for: Callable[[str], SweepLeases | None],
    store_for: Callable[[str, str], vt.ReconciliationStore | None],
    adapt: Callable[[object], vt.ProviderPort],
    alerts: SweepAlertSink,
    termination_alerts: vt.AlertSink,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    on_event: Callable[[Mapping[str, object]], None] = _discard,
    previously_absent: Mapping[str, frozenset[str]] | None = None,
    max_attempts: int = vt.DEFAULT_MAX_ATTEMPTS,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ClusterSweepResult:
    """One pass over every configured cluster. Each cluster's scopes come from its own live
    namespaces (organization AND project binding labels); each scope gets `sweep_once` with that
    organization's tenant-scoped lease store and reconciliation store. No database row is read
    across organizations.

    A cluster's labels and kube-system UID are customer-controlled data, not an authenticator: a
    scope is visited only when the deployment bound its organization to that cluster's context
    (`organizations`). A context bound to none is BLOCKED (`context_not_bound`); a namespace
    naming an organization not bound to its context is counted and alerted
    (`scope_org_not_bound`) and nothing of that organization is read, cleared or released."""
    raised: list[str] = []
    undelivered = 0

    async def alert(code: str, org: str | None = None, lease_id: str | None = None) -> None:
        nonlocal undelivered
        raised.append(code)
        try:
            await alerts.raise_alert(
                SweepAlert(
                    organization_id=org,
                    project_id=None,
                    request_id=request_id,
                    code=code,
                    lease_id=lease_id,
                )
            )
        except Exception:  # noqa: BLE001 -- reported in the result, never hidden
            undelivered += 1

    memory = dict(previously_absent or {})
    if not clusters:
        await alert("cluster_contexts_not_configured")
        return ClusterSweepResult((), 1, tuple(raised), undelivered, ())
    outcomes: list[ScopeOutcome] = []
    blocked = 0
    # (organization, scope digest) of every visited scope: a lease is "known" only where ITS
    # organization's pass visits its scope (a namespace rebound to another org is not).
    live_scopes: set[tuple[str, str]] = set()
    stores: dict[str, SweepLeases | None] = {}
    absent: dict[str, frozenset[str]] = {}
    unbound_scopes = 0
    # FTF-0808-F2: organizations bound to a context whose cluster could not be read this pass.
    unread_orgs: frozenset[str] = frozenset()
    for index, cluster in enumerate(clusters):
        allowed = getattr(cluster, "organizations", None)
        if not isinstance(allowed, frozenset) or not allowed:
            blocked += 1
            await alert("context_not_bound")
            continue
        try:
            found = await asyncio.to_thread(cluster.discover)
        except Exception:  # noqa: BLE001 -- an undiscoverable cluster is never "no scopes"
            found = None
        if not _is_discovery(found):
            blocked += 1
            # Its organizations' leases may live in this unread cluster: none is "unknown" here.
            unread_orgs |= allowed
            code = getattr(found, "code", None)
            await alert(_INVENTORY_ALERTS.get(str(code), "inventory_unreadable"))
            continue
        for count, code in (
            (found.invalid_namespaces, "namespace_binding_invalid"),  # type: ignore[union-attr]
            (found.unbound_job_namespaces, "unbound_factory_jobs"),  # type: ignore[union-attr]
            (found.conflicting_jobs, "namespace_binding_conflict"),  # type: ignore[union-attr]
        ):
            for _ in range(int(count)):
                await alert(code)
        for binding in found.bindings:  # type: ignore[union-attr]
            digest = found.scope_digest(binding)  # type: ignore[union-attr]
            org = binding.organization_id
            if not allowed.issuperset((org,)):
                unbound_scopes += 1
                await alert("scope_org_not_bound")
                continue
            live_scopes.add((org, digest))
            if stores.get(org, _UNSET) is _UNSET:
                try:
                    stores[org] = leases_for(org)
                except Exception:  # noqa: BLE001 -- sweep_once alerts lease_store_unavailable
                    stores[org] = None
            provider = cluster.provider_for(binding, stores[org])
            result = await sweep_once(
                SweepScope(
                    organization_id=org,
                    project_id=binding.project_id,
                    request_id=request_id,
                    max_attempts=max_attempts,
                ),
                cluster=provider,  # type: ignore[arg-type]
                leases=stores[org],
                port=adapt(provider),
                reconciliation_store=lambda live, org=org: store_for(org, live),  # type: ignore[misc]
                alerts=alerts,
                termination_alerts=termination_alerts,
                sleep=sleep,
                monotonic=monotonic,
                on_event=on_event,
                previously_absent=memory.get(_memory_key(org, digest), frozenset()),
                now=now,
            )
            absent[_memory_key(org, digest)] = result.absent_leases
            outcomes.append(ScopeOutcome(index, org, binding.project_id, digest, result))
    unknown: list[str] = []
    # "Matches no live scope" is meaningful only for an organization whose every bound context
    # was read this pass. A blocked or unbound context elsewhere does not silence the others:
    # the pass stays BLOCKED (exit 3, its alert), and their unknown-scope leases still alert.
    for org, leases in sorted(stores.items()):
        if leases is None or unread_orgs.issuperset((org,)):
            continue
        try:
            rows = await asyncio.to_thread(leases.list_active)
        except Exception:  # noqa: BLE001
            await alert("lease_store_unavailable", org)
            continue
        if not isinstance(rows, list) or len(rows) > MAX_ACTIVE_LEASES:
            await alert("lease_store_unavailable", org)
            continue
        for row in rows:
            fields = _lease_fields(row)
            if fields is None:
                await alert("lease_store_unavailable", org)
                break
            digest = fields[3]
            if digest is not None and (org, digest) not in live_scopes:
                unknown.append(str(fields[1]))
                await alert("lease_scope_unknown", org, str(fields[1]))
    return ClusterSweepResult(
        scopes=tuple(outcomes),
        blocked_clusters=blocked,
        alerts=tuple(raised),
        alerts_undelivered=undelivered,
        unknown_scope_leases=tuple(unknown),
        unbound_org_scopes=unbound_scopes,
        absent=absent,
    )


def _memory_key(org: str, digest: str) -> str:
    """The two-pass memory of one scope of one organization: another organization's scope with
    the same digest (a hostile cluster reporting this one's identity) never shares it."""
    return f"{org}\n{digest}"


def _is_discovery(value: object) -> bool:
    uid = getattr(value, "kube_system_uid", None)
    bindings = getattr(value, "bindings", None)
    counts = [
        getattr(value, n, None)
        for n in ("invalid_namespaces", "unbound_job_namespaces", "conflicting_jobs")
    ]
    return (
        isinstance(uid, str)
        and bool(uid)
        and isinstance(bindings, tuple)
        and all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in counts)
    )


# --- FTF-0809-P2: local_nvidia device leases that never beat ---------------------------------

LOCAL: Final = "local_nvidia"
# A device lease carries no project: the reconciliation record says so truthfully.
UNBOUND_PROJECT: Final = "unbound"
LOCAL_SCOPE: Final = vt.scope_digest(LOCAL)
# Claim refusals that mean "not ours (any more)": the lease is left alone and reported.
_CLAIM_LOST: Final = frozenset({"lease_has_heartbeat", "not_expired", "lease_not_active"})


class LocalClaims(Protocol):
    """FTF-0802's heartbeat store for one organization plus the P2 claim calls (0057)."""

    def unbeaten(self, provider: str) -> object: ...

    def claim_unbeaten(self, lease_id: uuid.UUID, provider: str) -> object: ...

    def claimed_unbeaten(self, provider: str) -> object: ...


class LocalLeases(Protocol):
    """FTF-0809-P3-F1: one organization's local lease store, read for a re-driven record's holder
    and fencing epoch (`LeaseStoreRefused` for a refused read)."""

    def get(self, lease_id: uuid.UUID) -> object: ...


@dataclass(frozen=True)
class LocalSweepResult:
    organizations: tuple[tuple[str, SweepResult], ...]
    alerts: tuple[str, ...]
    alerts_undelivered: int
    # FTF-0809-P3: the host's GPU compute processes against the swept organizations' leases.
    # `not_run` (no probe given, or no organization), `checked`, `BLOCKED_EXTERNAL` (no NVIDIA
    # tool on this host: nothing to read, said as such), `host_process_view_unavailable` (the
    # placement gives no host process view: a pod without hostPID; FTF-R008-P2c-QW),
    # `inventory_unreadable` or
    # `lease_store_unavailable` (either: nothing attributed, the pass is BLOCKED).
    gpu_check: str = "not_run"
    unattributed_devices: int = 0
    # The GPU check could not attribute (an unreadable process or lease list): the pass is BLOCKED.
    gpu_blocked: bool = False

    @property
    def needs_attention(self) -> bool:
        return bool(self.alerts) or any(r.needs_attention for _o, r in self.organizations)

    @property
    def status(self) -> str:
        # BLOCKED when no organization is configured (that pass raised its alert), any configured
        # one is BLOCKED, or the GPU check could not attribute.
        if (
            not self.organizations
            or any((r.status,) == (BLOCKED,) for _org, r in self.organizations)
            or self.gpu_blocked
        ):
            return BLOCKED
        return SWEPT

    @property
    def unresolved(self) -> bool:
        """FTF-0809-P3-F1: an orphan this pass could not clear (a terminate that did not verify, a
        record with no holder to bind, a re-drive that failed)."""
        return any(
            (f.classification,) == ("orphan_unresolved",)
            for _org, r in self.organizations
            for f in r.findings
        )

    @property
    def health(self) -> str:
        """What the liveness file records: BLOCKED (the sweeper could not work: configuration,
        store or probe), ATTENTION (it worked and left unresolved work) or SWEPT. An
        `unattributed_gpu_process` alert alone is information about another process, not the
        sweeper's unresolved work, and leaves it SWEPT."""
        if (self.status,) == (BLOCKED,):
            return BLOCKED
        return ATTENTION if self.unresolved else SWEPT

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "health": self.health,
            "needs_attention": self.needs_attention,
            "provider": LOCAL,
            "organizations": [
                {"organization_id": org, **result.to_dict()} for org, result in self.organizations
            ],
            "alerts": list(self.alerts),
            "alerts_undelivered": self.alerts_undelivered,
            "gpu_processes": {
                "check": self.gpu_check,
                "unattributed_devices": self.unattributed_devices,
            },
        }


GPU_NOT_PRESENT: Final = "BLOCKED_EXTERNAL"
# An NVIDIA GPU UUID as `nvidia-smi` prints it (also a bounded telemetry id).
GPU_UUID: Final = re.compile(r"GPU-[0-9a-fA-F-]{8,64}")
# FTF-0809-P3: the deployed sweeper is healthy while its last pass ended SWEPT no longer than
# LIVENESS_STALE_FACTOR times --every ago (the container healthcheck reads the liveness file).
LIVENESS_STALE_FACTOR: Final = 3


# FTF-0809-P3-F1: why the health check passes or fails, content-free, so an operator can tell
# unresolved orphan work (`attention`) from a sweeper that cannot work (`blocked`).
LIVENESS_REASONS: Final = ("healthy", "attention", "blocked", "stale", "unreadable")


def liveness_reason(text: str, now: float, every: float) -> str:
    """FTF-0809-P3-F1: one of LIVENESS_REASONS for a liveness file's content."""
    try:
        data = json.loads(text)
    except ValueError:
        return "unreadable"
    if not isinstance(data, dict) or set(data) != {"at", "status"}:
        return "unreadable"
    at, status = data["at"], data["status"]
    if isinstance(at, bool) or not isinstance(at, int | float):
        return "unreadable"
    if not 0 <= now - at <= every * LIVENESS_STALE_FACTOR:
        return "stale"
    if (status,) == (SWEPT,):
        return "healthy"
    if (status,) == (ATTENTION,):
        return "attention"
    if (status,) == (BLOCKED,):
        return "blocked"
    return "unreadable"


def liveness_healthy(text: str, now: float, every: float) -> bool:
    """FTF-0809-P3: whether a liveness file's content says the sweeper is alive and swept."""
    return liveness_reason(text, now, every) == "healthy"


class GpuProcessesAbsent(Exception):
    """FTF-0809-P3: this host has no NVIDIA tool to list GPU compute processes with (not an
    unreadable inventory: there is nothing to read here)."""


class HostProcessViewUnavailable(Exception):
    """FTF-R008-P2c-QW: this placement gives the sweeper no view of the host's processes (a
    Kubernetes pod without hostPID, FTF-0803), so GPU processes cannot be attributed here. Not
    "no GPU present" and not an unreadable inventory: the check cannot run in this placement."""


# FTF-R008-P2c-QW: the GPU check's answer when the placement gives no host process view.
HOST_PROCESS_VIEW_UNAVAILABLE: Final = "host_process_view_unavailable"


async def sweep_local(
    organizations: tuple[str, ...],
    *,
    request_id: str,
    claims_for: Callable[[str], LocalClaims | None],
    port_for: Callable[[str], vt.ProviderPort | None],
    store_for: Callable[[str], vt.ReconciliationStore | None],
    alerts: SweepAlertSink,
    termination_alerts: vt.AlertSink,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    on_event: Callable[[Mapping[str, object]], None] = _discard,
    max_attempts: int = vt.DEFAULT_MAX_ATTEMPTS,
    gpu_devices: Callable[[], frozenset[str]] | None = None,
    active_devices_for: Callable[[str], frozenset[str]] | None = None,
    leases_for: Callable[[str], LocalLeases | None] | None = None,
) -> LocalSweepResult:
    """One pass over the configured organizations' local device leases that NEVER beat (FTF-0802
    reaps the ones that stopped beating). Each is claimed first (0057: the claim and a late first
    beat collide on one primary key, the first commit wins) and only a claimed lease is
    terminated, through FTF-0808's verified path. Coverage limit: an organization this host's
    configuration does not list is not swept by this host.

    FTF-0809-P3: with `gpu_devices` (the host's GPU compute processes, as the device UUIDs they
    run on) and `active_devices_for`, a device that runs a compute process while no active lease
    of the swept organizations holds it is alerted (`unattributed_gpu_process`, its UUID only).
    Nothing is killed: a device leased by an organization this host does not sweep looks the
    same. No NVIDIA tool on the host is `BLOCKED_EXTERNAL`; an unreadable process list or lease
    store attributes nothing and makes the pass BLOCKED."""
    raised: list[str] = []
    undelivered = 0

    async def cluster_alert(code: str, device_uuid: str | None = None) -> None:
        nonlocal undelivered
        raised.append(code)
        try:
            await alerts.raise_alert(
                SweepAlert(
                    None,
                    None,
                    request_id=request_id,
                    code=code,
                    provider=LOCAL,
                    device_uuid=device_uuid,
                )
            )
        except Exception:  # noqa: BLE001 -- reported in the result, never hidden
            undelivered += 1

    if not organizations:
        await cluster_alert("organizations_not_configured")
        return LocalSweepResult((), tuple(raised), undelivered)
    outcomes: list[tuple[str, SweepResult]] = []
    for org in organizations:
        outcomes.append(
            (
                org,
                await _sweep_local_org(
                    org,
                    request_id=request_id,
                    claims_for=claims_for,
                    port_for=port_for,
                    store_for=store_for,
                    alerts=alerts,
                    termination_alerts=termination_alerts,
                    sleep=sleep,
                    monotonic=monotonic,
                    on_event=on_event,
                    max_attempts=max_attempts,
                    leases_for=leases_for,
                ),
            )
        )
    check, unattributed, blocked = "not_run", 0, False
    if gpu_devices is not None and active_devices_for is not None:
        check, unattributed, blocked = await _gpu_check(
            organizations, gpu_devices, active_devices_for, cluster_alert
        )
    return LocalSweepResult(
        tuple(outcomes),
        tuple(raised),
        undelivered,
        gpu_check=check,
        unattributed_devices=unattributed,
        gpu_blocked=blocked,
    )


class _KeepOpenEvidence:
    """FTF-0809-P3-F1: the store a re-driven open record is worked through. Only CLEARED is
    written; the intent and an unverified attempt's RECONCILIATION_REQUIRED are dropped, so a
    re-drive that cannot verify never overwrites the earlier record's request id, code or attempt
    count (Control-plane ruling 2026-12-03). The record stays open as it was."""

    def __init__(self, store: vt.ReconciliationStore) -> None:
        self._store = store

    async def read(self, key: str) -> vt.ReconciliationRecord | None:
        return await self._store.read(key)

    async def write(self, record: vt.ReconciliationRecord) -> None:
        if (record.state,) == (vt.CLEARED,):
            await self._store.write(record)


async def _local_lease_row(leases: LocalLeases | None, lease_id: str) -> tuple[str, int] | str:
    """FTF-0809-P3-F1: the holder and fencing epoch a re-driven local record is terminated under
    (FTF-0802-F1: a local terminate names both). No store (None has no `get`), a store fault or
    a malformed row is `lease_store_unavailable`; a lease the store does not hold is
    `lease_record_missing`."""
    try:
        row = await asyncio.to_thread(cast(Any, leases).get, uuid.UUID(lease_id))
    except LeaseStoreRefused:
        return "lease_record_missing"
    except Exception:  # noqa: BLE001
        return "lease_store_unavailable"
    holder, epoch = getattr(row, "holder_ref", None), getattr(row, "fencing_epoch", None)
    if not isinstance(holder, str) or type(epoch) is not int:
        return "lease_store_unavailable"
    return holder, epoch


async def _gpu_check(
    organizations: tuple[str, ...],
    gpu_devices: Callable[[], frozenset[str]],
    active_devices_for: Callable[[str], frozenset[str]],
    alert: Callable[..., Awaitable[None]],
) -> tuple[str, int, bool]:
    """FTF-0809-P3: alert each device running a GPU compute process that no active lease of the
    swept organizations holds. Read after this pass's terminations, so a device it just freed is
    judged as it is now."""
    try:
        running = await asyncio.to_thread(gpu_devices)
    except GpuProcessesAbsent:
        return GPU_NOT_PRESENT, 0, False
    except HostProcessViewUnavailable:
        return HOST_PROCESS_VIEW_UNAVAILABLE, 0, False
    except Exception:  # noqa: BLE001 -- an unreadable process list is never "no processes"
        await alert("inventory_unreadable")
        return "inventory_unreadable", 0, True
    if not isinstance(running, frozenset) or not all(isinstance(d, str) for d in running):
        await alert("inventory_unreadable")
        return "inventory_unreadable", 0, True
    leased: set[str] = set()
    for org in organizations:
        try:
            held = await asyncio.to_thread(active_devices_for, org)
        except Exception:  # noqa: BLE001 -- an unreadable lease list attributes nothing
            await alert("lease_store_unavailable")
            return "lease_store_unavailable", 0, True
        if not isinstance(held, frozenset):
            await alert("lease_store_unavailable")
            return "lease_store_unavailable", 0, True
        leased |= held
    unattributed = sorted(running - leased)
    for device in unattributed:
        await alert("unattributed_gpu_process", device)
    return "checked", len(unattributed), False


async def _sweep_local_org(
    org: str,
    *,
    request_id: str,
    claims_for: Callable[[str], LocalClaims | None],
    port_for: Callable[[str], vt.ProviderPort | None],
    store_for: Callable[[str], vt.ReconciliationStore | None],
    alerts: SweepAlertSink,
    termination_alerts: vt.AlertSink,
    sleep: Callable[[float], Awaitable[None]],
    monotonic: Callable[[], float],
    on_event: Callable[[Mapping[str, object]], None],
    max_attempts: int,
    leases_for: Callable[[str], LocalLeases | None] | None = None,
) -> SweepResult:
    raised: list[str] = []
    undelivered = 0
    findings: list[SweepFinding] = []
    terminations: list[Mapping[str, object]] = []

    async def alert(code: str, lease_id: str | None = None) -> None:
        nonlocal undelivered
        raised.append(code)
        try:
            await alerts.raise_alert(
                SweepAlert(
                    org, None, request_id=request_id, code=code, lease_id=lease_id, provider=LOCAL
                )
            )
        except Exception:  # noqa: BLE001 -- reported in the result, never hidden
            undelivered += 1

    async def blocked(code: str) -> SweepResult:
        await alert(code)
        return SweepResult(
            status=BLOCKED,
            code=code,
            findings=tuple(findings),
            alerts=tuple(raised),
            alerts_undelivered=undelivered,
            terminations=tuple(terminations),
            provider=LOCAL,
        )

    built: list[object] = []
    for factory in (claims_for, port_for, store_for):
        try:
            built.append(factory(org))
        except Exception:  # noqa: BLE001 -- a store that cannot be built is none: alerted
            built.append(None)
    claims, port, store = built
    # A missing claim store fails its first read below (lease_store_unavailable, alerted).
    if port is None:
        return await blocked("lease_store_unavailable")
    if store is None:
        return await blocked("reconciliation_store_unavailable")
    claims = cast(LocalClaims, claims)
    try:
        unbeaten = await asyncio.to_thread(claims.unbeaten, LOCAL)
    except Exception:  # noqa: BLE001
        return await blocked("lease_store_unavailable")
    if not isinstance(unbeaten, list) or len(unbeaten) > MAX_ACTIVE_LEASES:
        return await blocked("lease_store_unavailable")
    for lease_id in unbeaten:
        try:
            await asyncio.to_thread(claims.claim_unbeaten, uuid.UUID(str(lease_id)), LOCAL)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None)
            if isinstance(code, str) and _CLAIM_LOST.issuperset((code,)):
                # A beat won (or the lease left its unbeaten state): it is not ours. Left alone.
                findings.append(SweepFinding(str(lease_id), "claim_lost", code))
                continue
            return await blocked("lease_store_unavailable")
    try:
        claimed = await asyncio.to_thread(claims.claimed_unbeaten, LOCAL)
    except Exception:  # noqa: BLE001
        return await blocked("lease_store_unavailable")
    if not isinstance(claimed, list) or len(claimed) > MAX_ACTIVE_LEASES:
        return await blocked("lease_store_unavailable")
    for lease in claimed:
        lease_id, holder = getattr(lease, "lease_id", None), getattr(lease, "holder_ref", None)
        if not isinstance(lease_id, str) or not isinstance(holder, str):
            return await blocked("lease_store_unavailable")
        request = vt.TerminationRequest(
            organization_id=org,
            project_id=UNBOUND_PROJECT,
            job_id=lease_id,
            lease_id=lease_id,
            provider=LOCAL,
            request_id=f"sweep-{uuid.uuid4()}",
            holder_ref=holder,
            fencing_epoch=getattr(lease, "fencing_epoch", None),
            max_attempts=max_attempts,
        )
        result = await vt.terminate_and_verify(
            request,
            provider=cast(vt.ProviderPort, port),
            store=cast(vt.ReconciliationStore, store),
            alerts=termination_alerts,
            sleep=sleep,
            monotonic=monotonic,
            on_event=on_event,
        )
        terminations.append(result.to_dict())
        if (result.status,) == (vt.CLEARED,):
            findings.append(SweepFinding(lease_id, "unbeaten_cleared", result.code))
            continue
        if (result.status,) == (vt.REFUSED,):
            await alert("orphan_termination_refused", lease_id)
        # RECONCILIATION_REQUIRED raised FTF-0808's own alert; the claim row keeps it in the
        # next pass's claimed list, so it is re-driven until it clears.
        findings.append(SweepFinding(lease_id, "orphan_unresolved", result.code))

    # FTF-0809-P3-F1: this organization's unfinished local records (a pass, a service or an
    # operator CLI that died between the intent write and CLEARED, an earlier
    # RECONCILIATION_REQUIRED) are re-driven here, every pass, through the same verified path.
    # A released lease reads back absent and the record clears; one that cannot be cleared is
    # alerted and makes the pass need attention. Records this pass already worked are skipped.
    handled = {f.lease_id for f in findings}
    try:
        open_records = await getattr(store, "list_open")(LOCAL)  # noqa: B009
    except Exception:  # noqa: BLE001 -- an unreadable record list is never "none open"
        return await blocked("reconciliation_store_unavailable")
    if not isinstance(open_records, list) or len(open_records) > MAX_OPEN_RECORDS:
        return await blocked("reconciliation_store_unavailable")
    leases: LocalLeases | None = None
    for record in open_records:
        if not isinstance(record, vt.ReconciliationRecord):
            return await blocked("reconciliation_store_unavailable")
        if (record.organization_id, record.provider) != (org, LOCAL) or not {
            record.lease_id
        }.isdisjoint(handled):
            continue
        if leases is None:
            try:
                leases = leases_for(org) if leases_for is not None else None
            except Exception:  # noqa: BLE001 -- no lease store: the record cannot be worked
                leases = None
        lease_id = record.lease_id
        row = await _local_lease_row(leases, lease_id)
        if isinstance(row, str):
            # No holder to bind the terminate to: never cleared, alerted every pass, left open
            # for an operator's reconcile (Control-plane ruling 2026-12-03).
            await alert("orphan_termination_refused", lease_id)
            findings.append(SweepFinding(lease_id, "orphan_unresolved", row))
            continue
        holder, epoch = row
        request = vt.TerminationRequest(
            organization_id=org,
            project_id=record.project_id,
            job_id=record.job_id,
            lease_id=lease_id,
            provider=LOCAL,
            request_id=f"sweep-{uuid.uuid4()}",
            holder_ref=holder,
            fencing_epoch=epoch,
            max_attempts=max_attempts,
        )
        result = await vt.terminate_and_verify(
            request,
            provider=cast(vt.ProviderPort, port),
            store=_KeepOpenEvidence(cast(vt.ReconciliationStore, store)),
            alerts=termination_alerts,
            sleep=sleep,
            monotonic=monotonic,
            on_event=on_event,
        )
        line = dict(result.to_dict())
        if (result.status,) != (vt.CLEARED,):
            # Nothing was written: the record stored is still the earlier one.
            line["record"] = record.to_dict()
        terminations.append(line)
        if (result.status,) == (vt.CLEARED,):
            findings.append(SweepFinding(lease_id, "record_cleared", result.code))
            continue
        if (result.status,) == (vt.REFUSED,):
            await alert("orphan_termination_refused", lease_id)
        findings.append(SweepFinding(lease_id, "orphan_unresolved", result.code))
    return SweepResult(
        status=SWEPT,
        code="swept",
        findings=tuple(findings),
        alerts=tuple(raised),
        alerts_undelivered=undelivered,
        terminations=tuple(terminations),
        provider=LOCAL,
    )
