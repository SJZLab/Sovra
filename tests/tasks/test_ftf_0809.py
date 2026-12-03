#!/usr/bin/env python3
# mypy: disable-error-code="func-returns-value,name-defined,arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign,no-redef,operator"
# ruff: noqa: E501
"""FTF-0809 task proof (no network, no cluster, no GPU): the orphan-resource sweeper
`workers/training/orphan_resource_sweeper.py`, its provider surface
(`BYOCKubernetesProvider.sweep_inventory_now`), its closed `sweeper_alert` event and its live caller
`python -m workers.training byoc-kubernetes sweep`.

The cluster is FTF-0804's scripted kubectl (`FakeK8s`: JSON objects, kubectl's error wording, label
selectors applied); the Jobs are made by the REAL provider (real signed identity, real lease rows
with the live scope digest) and terminated through FTF-0808's REAL `terminate_and_verify`.

A  ownership: a signed, leased, in-scope Job whose lease is released is terminated and verified
   gone; an active lease is left; another organization's Job, a Factory-prefixed lookalike with no
   or a forged signature, a lease of another scope, a pre-0054 lease without scope, a missing
   lease record and a superseded lease are never touched (negative acceptance 1)
B  lost credentials and unreadable state alert, never a silent skip: 401, 403, "must be logged in",
   an unreachable cluster, no identity key, no lease store, a failing lease store, no
   reconciliation store, an oversized inventory (negative acceptance 2)
C  unknown termination: a Job that will not die ends RECONCILIATION_REQUIRED with the open pending
   charge and FTF-0808's alert; a CLEARED record with the Job still present alerts and is not
   re-driven; an undeliverable alert is counted, never hides the state
D  the closed `sweeper_alert` event (FTF-0903 sink) equals the module's alert codes
E  the live caller: `byoc-kubernetes sweep` end to end through the real CLI -- exit codes, one JSON
   line per pass, the 60 s cadence, the alert on stderr, bounded `--every` / `--passes`
F  fault injection: the protections above, removed one at a time, turn these checks red

Live proof: tests/integration/test_ftf_0809_sweeper.py (kind cluster + Postgres, CI job
byoc-kubernetes-integration).

Run: `uv run python3 tests/tasks/test_ftf_0809.py`
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import importlib.util
import io
import json
import sys
import tempfile
import types
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import workers.training.__main__ as worker  # noqa: E402
import workers.training.byoc_kubernetes_provider as bk  # noqa: E402
import workers.training.orphan_resource_sweeper as sw  # noqa: E402
import workers.training.verified_termination as vt  # noqa: E402
from packages.security import content_free_telemetry as cft  # noqa: E402

_failures: list[str] = []
_count = 0


def check(tag: str, description: str, condition: object) -> None:
    global _count
    _count += 1
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] FTF-0809-{tag}: {description}")
    if not condition:
        _failures.append(f"FTF-0809-{tag}: {description}")


def _load_0804():
    spec = importlib.util.spec_from_file_location(
        "t0804_for_0809", ROOT / "tests" / "tasks" / "test_ftf_0804.py"
    )
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


t4 = _load_0804()
LIVE = vt.scope_digest("byoc_kubernetes", "ks-uid", t4.NS)


class MemStore:
    """FTF-0808's ReconciliationStore port in memory (the durable one is proven in FTF-0808-P2)."""

    def __init__(self, fail_read=False) -> None:
        self.rows: dict[str, vt.ReconciliationRecord] = {}
        self.fail_read = fail_read

    async def read(self, key):
        if self.fail_read:
            raise RuntimeError("down")
        return self.rows.get(key)

    async def write(self, record):
        self.rows[record.key] = record

    async def list_open(self, provider):
        if self.fail_read:
            raise RuntimeError("down")
        return [r for r in self.rows.values() if r.provider == provider and r.state != "CLEARED"]


class Alerts:
    def __init__(self, fail=False) -> None:
        self.raised: list = []
        self.fail = fail

    async def raise_alert(self, alert) -> None:
        self.raised.append(alert)
        if self.fail:
            raise RuntimeError("alert transport down")


async def _no_sleep(_seconds):
    return None


@dataclasses.dataclass
class World:
    k: object
    leases: object
    store: MemStore
    alerts: Alerts
    termination_alerts: Alerts
    events: list


NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=1)


def with_list_active(leases):
    """FTF-0804's job-lease double plus FTF-0809's read-only `list_active` (active rows in epoch
    order, each with its acquisition time: an hour before NOW unless `leases.acquired` says
    otherwise, None meaning unknown)."""
    if not hasattr(leases, "acquired"):
        leases.acquired = {}
        leases.list_active = lambda: [
            types.SimpleNamespace(
                lease_record_id=r.lease_record_id,
                resource_id=r.resource_id,
                state=r.state,
                scope_digest=r.scope_digest,
                acquired_at=leases.acquired.get(r.lease_record_id, OLD),
            )
            for r in sorted(leases.rows.values(), key=lambda r: r.fencing_epoch)
            if r.state == "active"
        ]
    return leases


def world() -> World:
    k = t4.FakeK8s()
    return World(k, with_list_active(t4.leases_of(k)), MemStore(), Alerts(), Alerts(), [])


def sweep(
    w: World,
    provider=None,
    leases="same",
    store="same",
    alerts=None,
    sweeper=None,
    absent=frozenset(),
):
    p = provider or t4.provider(w.k)
    mod = sweeper or sw
    return asyncio.run(
        mod.sweep_once(
            mod.SweepScope(organization_id=t4.ORG, project_id=t4.PROJ, request_id="sweep-req-1"),
            cluster=p,
            leases=w.leases if leases == "same" else leases,
            port=vt.adapt_byoc_provider(p),
            reconciliation_store=(lambda live: w.store) if store == "same" else store,
            alerts=alerts or w.alerts,
            termination_alerts=w.termination_alerts,
            sleep=_no_sleep,
            on_event=w.events.append,
            previously_absent=absent,
            now=lambda: NOW,
        )
    )


def job(w: World, holder="holder-1"):
    lease = t4.provider(w.k).provision_now(t4.request(holder_ref=holder))
    assert isinstance(lease, bk.KubernetesJobLease), lease
    return lease


def release(w: World, lease) -> None:
    w.leases.rows[lease.lease_record_id] = dataclasses.replace(
        w.leases.rows[lease.lease_record_id], state="released"
    )


def job_named(w: World, lease) -> dict:
    return w.k.jobs[lease.job_name]


def superseded_after_first_read(find):
    """The store's newest lease of a Job: the real one on the first read, then a newer ACTIVE
    lease of the same Job (another record, same holder) on every later read."""
    reads = []

    def newest(resource_id):
        row = find(resource_id)
        reads.append(resource_id)
        if len(reads) == 1 or row is None:
            return row
        return dataclasses.replace(
            row,
            lease_record_id=str(uuid.uuid5(uuid.NAMESPACE_OID, resource_id)),
            state="active",
            fencing_epoch=row.fencing_epoch + 1,
        )

    return newest


def classes(result) -> list[str]:
    return [f.classification for f in result.findings]


def deletes(w: World) -> list:
    return [c for c in w.k.calls if "delete" in c[0]]


# --- A: ownership ---------------------------------------------------------------------------------


def section_a() -> None:
    w = world()
    lease = job(w)
    result = sweep(w)
    check(
        "A1",
        f"an active lease's Job is in_use and untouched ({classes(result)})",
        result.status == "SWEPT"
        and classes(result) == ["in_use"]
        and lease.job_name in w.k.jobs
        and not deletes(w)
        and not result.alerts,
    )
    release(w, lease)
    result = sweep(w)
    record = w.store.rows.get(f"{t4.ORG}/{lease.lease_id}/{lease.lease_id}")
    check(
        "A2",
        "a released lease's Job is an orphan: terminated, verified gone, record CLEARED",
        classes(result) == ["orphan_cleared"]
        and lease.job_name not in w.k.jobs
        and record is not None
        and record.state == "CLEARED"
        and not result.alerts
        and not result.needs_attention,
    )
    check(
        "A2b",
        "the orphan's termination was FTF-0808's verified run (one delete, a read-back)",
        len(deletes(w)) == 1 and result.terminations[0]["status"] == "CLEARED",
    )

    # Another organization's GPU job in the same namespace: never selected, never touched.
    w = world()
    mine = job(w)
    foreign = json.loads(json.dumps(job_named(w, mine)))
    foreign["metadata"]["name"] = "sovra-job-" + "f" * 20
    foreign["metadata"]["labels"][bk.ORGANIZATION_LABEL] = t4.OTHER_ORG
    w.k.jobs[foreign["metadata"]["name"]] = foreign
    release(w, mine)
    result = sweep(w)
    check(
        "A3",
        "another organization's Job (same namespace, Factory name prefix, released lease id) is "
        "not touched; only this tenant's orphan is",
        foreign["metadata"]["name"] in w.k.jobs
        and mine.job_name not in w.k.jobs
        and all(foreign["metadata"]["name"] not in str(c[0]) for c in deletes(w)),
    )
    # A kubectl that ignores the selector: the label re-check still drops the foreign Job.
    w = world()
    mine = job(w)
    w.k.jobs["sovra-job-other"] = {
        **json.loads(json.dumps(job_named(w, mine))),
    }
    w.k.jobs["sovra-job-other"]["metadata"]["name"] = "sovra-job-other"
    w.k.jobs["sovra-job-other"]["metadata"]["labels"][bk.ORGANIZATION_LABEL] = t4.OTHER_ORG
    w.k.ignore_selector = True
    release(w, mine)
    result = sweep(w)
    check(
        "A4",
        "a selector the server ignores: the foreign Job is dropped by the label re-check",
        "sovra-job-other" in w.k.jobs and classes(result) == ["orphan_cleared"],
    )

    # A lookalike: Factory name prefix, this tenant's labels and a lease label, no signature.
    w = world()
    mine = job(w)
    fake = json.loads(json.dumps(job_named(w, mine)))
    fake["metadata"]["name"] = "sovra-job-lookalike00000"
    fake["metadata"]["labels"][bk.LEASE_LABEL] = str(uuid.uuid4())
    fake["metadata"]["annotations"].pop(bk.IDENTITY_ANNOTATION)
    w.k.jobs[fake["metadata"]["name"]] = fake
    result = sweep(w)
    check(
        "A5",
        f"an unsigned Factory-named lookalike is unowned and untouched ({classes(result)})",
        sorted(classes(result)) == ["in_use", "unowned"]
        and fake["metadata"]["name"] in w.k.jobs
        and not deletes(w),
    )
    # The same Job's identity signed with ANOTHER key: unowned, even with its lease released.
    w = world()
    mine = job(w)
    other_key = t4.provider(w.k)
    other_key._identity_key = bytes(range(1, 33))
    release(w, mine)
    result = sweep(w, provider=other_key)
    check(
        "A6",
        "a signature that does not verify with this provider's key: unowned, never deleted",
        classes(result) == ["unowned"] and mine.job_name in w.k.jobs and not deletes(w),
    )
    # A Job with no lease label at all.
    w = world()
    mine = job(w)
    del job_named(w, mine)["metadata"]["labels"][bk.LEASE_LABEL]
    release(w, mine)
    result = sweep(w)
    check(
        "A7",
        "a tenant-labelled Job with no lease label: unowned, untouched",
        classes(result) == ["unowned"] and result.findings[0].lease_id is None and not deletes(w),
    )

    # Lease of another scope (another cluster or namespace wrote it): untouched.
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], state="released", scope_digest="0" * 64
    )
    result = sweep(w)
    check(
        "A8",
        "a released lease written for another scope: scope_mismatch, untouched",
        classes(result) == ["scope_mismatch"] and not deletes(w),
    )
    # A pre-0054 lease (no scope): untouched, released or not.
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], state="released", scope_digest=None
    )
    result = sweep(w)
    check(
        "A9",
        "a released lease without a stored scope (pre-0054): scope_unverified, untouched",
        classes(result) == ["scope_unverified"] and not deletes(w),
    )
    # The signed lease record is missing from the store: alert, untouched.
    w = world()
    mine = job(w)
    del w.leases.rows[mine.lease_record_id]
    result = sweep(w)
    check(
        "A10",
        "a signed Job whose lease record is gone: lease_record_missing, one alert, untouched",
        classes(result) == ["lease_record_missing"]
        and [a.code for a in w.alerts.raised] == ["lease_record_missing"]
        and w.alerts.raised[0].lease_id == mine.lease_id
        and not deletes(w)
        and result.needs_attention,
    )
    # The signed record is another Job's lease (a swapped row): no authority.
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], state="released", resource_id=str(uuid.uuid4())
    )
    result = sweep(w)
    check(
        "A11",
        "the signed record names another Job's lease: lease_record_missing, untouched",
        classes(result) == ["lease_record_missing"] and not deletes(w),
    )
    # Superseded: the signed lease is released but a newer active lease holds the same Job.
    w = world()
    mine = job(w)
    release(w, mine)
    newer = bk.JobLeaseRow(str(uuid.uuid4()), "holder-1", mine.lease_id, "active", 999, LIVE)
    w.leases.rows[newer.lease_record_id] = newer
    result = sweep(w)
    check(
        "A12",
        "a newer active lease on the same Job (holder replay): lease_superseded, untouched",
        classes(result) == ["lease_superseded"] and not deletes(w),
    )
    # The newest lease is read in the same step as the delete: a lease replaced since keeps its Job.
    w = world()
    mine = job(w)
    release(w, mine)
    original_find = w.leases.find

    def newer_active(resource_id):
        row = original_find(resource_id)
        return dataclasses.replace(row, lease_record_id=str(uuid.uuid4()), state="active")

    w.leases.find = newer_active
    result = sweep(w)
    check(
        "A13",
        "the Job's newest lease is not the signed one: lease_superseded, untouched",
        classes(result) == ["lease_superseded"] and not deletes(w),
    )
    w.leases.find = original_find

    # Pre-review round 1, B1, then the FTF-0808-F1 certification's ruling (i): the holder tries to
    # re-adopt the orphan (provision replay) right after the pass read "released". A released lease
    # is final for its Job: the re-adoption is refused, the sweep finishes, nothing half-owned.
    w = world()
    mine = job(w)
    release(w, mine)
    original_find = w.leases.find
    raced = []

    def find_then_readopt(resource_id):
        row = original_find(resource_id)
        if not raced:
            raced.append(None)  # once: the provider's own read below goes to the store
            raced[0] = t4.provider(w.k).provision_now(t4.request(holder_ref="holder-1"))
        return row

    w.leases.find = find_then_readopt
    result = sweep(w)
    w.leases.find = original_find
    actives = [r for r in w.leases.rows.values() if r.state == "active"]
    check(
        "A16",
        "a re-adoption between the sweep's read and its delete is refused (lease_not_active), no "
        "new lease is written, the sweep deletes the Job and records CLEARED: nothing half-owned",
        (getattr(raced[0], "status", None), getattr(raced[0], "code", None))
        == ("REFUSED", "lease_not_active")
        and mine.job_name not in w.k.jobs
        and not actives
        and len(w.leases.rows) == 1
        and classes(result) == ["orphan_cleared"]
        and [r.state for r in w.store.rows.values()] == ["CLEARED"],
    )

    # A newer ACTIVE lease of the Job appears between the pass's read and the delete (any path
    # that writes one): every terminate attempt re-reads the authority, so the Job is kept.
    w = world()
    mine = job(w)
    release(w, mine)
    w.leases.find = superseded_after_first_read(w.leases.find)
    result = sweep(w)
    check(
        "A16b",
        "a lease superseding the orphan's after the pass's read keeps the Job: no delete, the pass "
        "reports it unresolved with FTF-0808's termination_refused",
        mine.job_name in w.k.jobs
        and not deletes(w)
        and classes(result) == ["orphan_unresolved"]
        and result.findings[0].code == "termination_refused",
    )

    # Mixed namespace: only the orphan goes.
    w = world()
    a = job(w, "holder-a")
    b = job(w, "holder-b")
    c = job(w, "holder-c")
    release(w, b)
    result = sweep(w)
    counts = result.counts()
    check(
        "A14",
        f"three Jobs, one orphan: exactly that one deleted ({counts})",
        counts["in_use"] == 2
        and counts["orphan_cleared"] == 1
        and b.job_name not in w.k.jobs
        and a.job_name in w.k.jobs
        and c.job_name in w.k.jobs,
    )
    check(
        "A15",
        "every finding is emitted as a content-free event (name, request, lease, class)",
        sorted(e["code"] for e in w.events if e.get("event") == "sweep_finding")
        == ["in_use", "in_use", "orphan_cleared"]
        and all(
            set(e) == {"event", "request_id", "lease_id", "code"}
            for e in w.events
            if e.get("event") == "sweep_finding"
        ),
    )


# --- B: lost credentials alert ----------------------------------------------------------------------


def section_b() -> None:
    def blocked_case(tag, why, mutate, code, provider=None, **kw):
        w = world()
        mine = job(w)
        release(w, mine)
        mutate(w)
        result = sweep(w, provider=provider(w) if provider else None, **kw)
        check(
            tag,
            f"{why}: BLOCKED {code}, one sweeper alert, nothing deleted ({result.status} {result.code} {[a.code for a in w.alerts.raised]})",
            result.status == "BLOCKED"
            and result.code == code
            and [a.code for a in w.alerts.raised] == [code]
            and mine.job_name in w.k.jobs
            and not deletes(w)
            and result.needs_attention,
        )
        return w, result

    unauthorized = t4.R(1, "", "error: You must be logged in to the server (Unauthorized)")
    blocked_case(
        "B1",
        "a credential the API server rejects (must be logged in)",
        lambda w: w.k.fail.__setitem__("jobs", unauthorized),
        "credentials_lost",
    )
    blocked_case(
        "B2",
        "HTTP 401 on the kube-system identity read",
        lambda w: w.k.fail.__setitem__(
            "kube-system",
            t4.R(
                1,
                "",
                "Error from server (Unauthorized): the server has asked for the client to provide credentials",
            ),
        ),
        "credentials_lost",
    )
    blocked_case(
        "B3",
        "RBAC revoked (403 Forbidden listing jobs)",
        lambda w: w.k.fail.__setitem__(
            "jobs",
            t4.R(
                1,
                "",
                'Error from server (Forbidden): jobs.batch is forbidden: User "x" cannot list',
            ),
        ),
        "credentials_lost",
    )
    blocked_case(
        "B4",
        "an unreachable cluster",
        lambda w: w.k.fail.__setitem__(
            "jobs", t4.R(1, "", "The connection to the server 10.0.0.1:6443 was refused")
        ),
        "cluster_unreachable",
    )
    blocked_case(
        "B4b",
        "a job list that is not JSON",
        lambda w: w.k.fail.__setitem__("jobs", t4.R(0, "<html>", "")),
        "cluster_unreachable",
    )
    blocked_case(
        "B4c",
        "a job list without items",
        lambda w: w.k.fail.__setitem__("jobs", t4.R(0, "{}", "")),
        "cluster_unreachable",
    )
    blocked_case(
        "B4d",
        "a kube-system namespace with no uid",
        lambda w: w.k.fail.__setitem__("kube-system", t4.R(0, json.dumps({"metadata": {}}), "")),
        "cluster_unreachable",
    )

    def no_key(w):
        p = t4.provider(w.k)
        p._identity_key = None
        return p

    blocked_case(
        "B5",
        "no job identity key (secret reference lost)",
        lambda w: None,
        "identity_key_not_configured",
        provider=no_key,
    )
    # No lease store: alerts even when the cluster would show nothing at all.
    w = world()
    result = sweep(w, leases=None)
    check(
        "B6",
        "no lease store (no database credentials): BLOCKED lease_store_unavailable + alert, "
        "before any cluster call",
        result.status == "BLOCKED"
        and result.code == "lease_store_unavailable"
        and [a.code for a in w.alerts.raised] == ["lease_store_unavailable"]
        and not w.k.calls,
    )

    class Broken:
        def get(self, _id):
            raise RuntimeError("db down")

        def find(self, _id):
            raise RuntimeError("db down")

    w, result = blocked_case(
        "B7", "a lease store that fails", lambda w: None, "lease_store_unavailable", leases=Broken()
    )
    w = world()
    mine = job(w)
    release(w, mine)
    result = sweep(w, store=lambda live: None)
    check(
        "B8",
        "no reconciliation store: BLOCKED reconciliation_store_unavailable + alert, orphan kept",
        result.status == "BLOCKED"
        and result.code == "reconciliation_store_unavailable"
        and [a.code for a in w.alerts.raised] == ["reconciliation_store_unavailable"]
        and mine.job_name in w.k.jobs,
    )

    def raising(_live):
        raise RuntimeError("SOVRA_DATABASE_URL")

    w = world()
    mine = job(w)
    release(w, mine)
    result = sweep(w, store=raising)
    check(
        "B8b",
        "a reconciliation store that cannot be built: the same BLOCKED + alert",
        result.code == "reconciliation_store_unavailable" and mine.job_name in w.k.jobs,
    )
    w = world()
    w.store.fail_read = True
    mine = job(w)
    release(w, mine)
    result = sweep(w)
    check(
        "B9",
        "a reconciliation store that cannot be read: the orphan is unresolved with an alert, the "
        "Job kept (FTF-0808 refuses before any delete), and the pass is BLOCKED when its open "
        "records cannot be listed",
        classes(result) == ["orphan_unresolved"]
        and result.status == "BLOCKED"
        and result.code == "reconciliation_store_unavailable"
        and [a.code for a in w.alerts.raised]
        == ["reconciliation_store_unavailable", "reconciliation_store_unavailable"]
        and mine.job_name in w.k.jobs
        and result.needs_attention,
    )
    w = world()
    for i in range(bk.MAX_SWEEP_JOBS + 1):
        w.k.jobs[f"x{i}"] = {
            "metadata": {
                "name": f"x{i}",
                "labels": {bk.ORGANIZATION_LABEL: t4.ORG, bk.PROJECT_LABEL: t4.PROJ},
            }
        }
    result = sweep(w)
    check(
        "B10",
        f"more than {bk.MAX_SWEEP_JOBS} Jobs: BLOCKED with an alert, never a cut inventory",
        result.status == "BLOCKED" and result.code == "inventory_unreadable" and not deletes(w),
    )

    class Raising:
        def sweep_inventory_now(self):
            raise OSError("kubectl missing")

    w = world()
    result = asyncio.run(
        sw.sweep_once(
            sw.SweepScope(t4.ORG, t4.PROJ, "r"),
            cluster=Raising(),
            leases=w.leases,
            port=vt.adapt_byoc_provider(t4.provider(w.k)),
            reconciliation_store=lambda live: w.store,
            alerts=w.alerts,
            termination_alerts=w.termination_alerts,
        )
    )
    check(
        "B11",
        "an inventory call that raises: BLOCKED inventory_unreadable + alert",
        (result.status, result.code) == ("BLOCKED", "inventory_unreadable")
        and [a.code for a in w.alerts.raised] == ["inventory_unreadable"],
    )
    w = world()
    w.k.jobs = {}
    result = sweep(w, alerts=Alerts(fail=True), leases=None)
    check(
        "B12",
        "an alert that cannot be delivered is counted; the pass is still BLOCKED",
        result.status == "BLOCKED" and result.alerts_undelivered == 1 and result.needs_attention,
    )
    w = world()
    result = sweep(w)
    check(
        "B13",
        "an empty, readable namespace: SWEPT with nothing found and no alert",
        result.status == "SWEPT"
        and not result.findings
        and not result.alerts
        and not result.needs_attention,
    )


# --- C: unknown termination ---------------------------------------------------------------------------


def section_c() -> None:
    w = world()
    mine = job(w)
    release(w, mine)
    w.k.delete_keeps = True
    result = sweep(w)
    record = w.store.rows[f"{t4.ORG}/{mine.lease_id}/{mine.lease_id}"]
    check(
        "C1",
        "a Job that will not die: orphan_unresolved, record RECONCILIATION_REQUIRED with the "
        "pending charge open, FTF-0808's reconciliation alert raised",
        classes(result) == ["orphan_unresolved"]
        and record.state == "RECONCILIATION_REQUIRED"
        and record.pending_charges_open
        and len(w.termination_alerts.raised) == 1
        and result.needs_attention,
    )
    w.k.delete_keeps = False
    result = sweep(w)
    check(
        "C2",
        "the next pass re-drives it and clears it once it is gone",
        classes(result) == ["orphan_cleared"]
        and w.store.rows[f"{t4.ORG}/{mine.lease_id}/{mine.lease_id}"].state == "CLEARED",
    )
    # A CLEARED record while the Job is still here: alert, never re-driven by the replay.
    w = world()
    mine = job(w)
    release(w, mine)
    key = f"{t4.ORG}/{mine.lease_id}/{mine.lease_id}"
    w.store.rows[key] = vt.ReconciliationRecord(
        key,
        t4.ORG,
        t4.PROJ,
        mine.lease_id,
        mine.lease_id,
        "byoc_kubernetes",
        "CLEARED",
        1,
        "verified_absent",
        False,
        "r",
    )
    result = sweep(w)
    check(
        "C3",
        "a CLEARED record but the Job is present: cleared_but_present, one alert, no delete",
        classes(result) == ["cleared_but_present"]
        and [a.code for a in w.alerts.raised] == ["cleared_resource_present"]
        and not deletes(w)
        and result.needs_attention,
    )


# --- D: the closed alert event ------------------------------------------------------------------------


def section_d() -> None:
    check("D1", "sweeper_alert is a closed FTF-0903 event kind", "sweeper_alert" in cft.EVENT_KINDS)
    check(
        "D2",
        "its codes are exactly the sweeper's alert codes",
        cft.SWEEPER_ALERT_CODES == sw.ALERT_CODES,
    )
    alert = sw.SweepAlert(t4.ORG, t4.PROJ, "req-1", "credentials_lost")
    event = cft.emit_event("sweeper_alert", alert.to_dict())
    check(
        "D3",
        "an alert without a lease emits with exactly the content-free fields",
        set(event.fields) == {"organization_id", "project_id", "request_id", "provider", "code"},
    )
    with_lease = cft.emit_event(
        "sweeper_alert",
        sw.SweepAlert(t4.ORG, t4.PROJ, "r", "lease_record_missing", str(uuid.uuid4())).to_dict(),
    )
    check("D4", "an alert with a lease carries its id", "lease_id" in with_lease.fields)
    for bad, why in (
        ({**alert.to_dict(), "code": "made_up"}, "an unknown code"),
        ({**alert.to_dict(), "detail": "kubectl said x"}, "a free-text field"),
        ({**alert.to_dict(), "provider": "aws"}, "an unknown provider"),
    ):
        try:
            cft.emit_event("sweeper_alert", bad)
            refused = False
        except cft.ContentFreeTelemetryError:
            refused = True
        check("D5", f"{why} is refused by the closed schema", refused)


# --- E: the live caller -------------------------------------------------------------------------------


class ClusterK8s(t4.FakeK8s):
    """FTF-0804's scripted kubectl plus what the cluster-level sweep reads: every namespace that
    carries the organization label and every Job carrying it in any namespace (`-n` honoured)."""

    def __init__(self) -> None:
        super().__init__()
        self.extra_namespaces: list[dict] = []

    def __call__(self, args, *, stdin=None, timeout=60.0):
        args = list(args)
        if "get" in args:
            what = args[args.index("get") + 1]
            if what == "namespaces":
                self.calls.append((tuple(args), stdin, timeout))
                if "namespaces" in self.fail:
                    return self.fail["namespaces"]
                items = [ns for ns in [self.namespace, *self.extra_namespaces] if ns]
                return t4.R(0, json.dumps({"items": items}), "")
            if what == "jobs" and "--all-namespaces" in args:
                self.calls.append((tuple(args), stdin, timeout))
                if "all-jobs" in self.fail:
                    return self.fail["all-jobs"]
                key = bk.ORGANIZATION_LABEL
                items = [j for j in self.jobs.values() if key in j["metadata"].get("labels", {})]
                return t4.R(0, json.dumps({"items": items}), "")
            if what == "jobs" and "-n" in args:
                namespace = args[args.index("-n") + 1]
                answer = super().__call__(args, stdin=stdin, timeout=timeout)
                if answer.returncode != 0:
                    return answer
                listed = json.loads(answer.stdout)
                listed["items"] = [
                    j for j in listed["items"] if j["metadata"].get("namespace", t4.NS) == namespace
                ]
                return t4.R(0, json.dumps(listed), "")
        return super().__call__(args, stdin=stdin, timeout=timeout)


def cluster_world() -> World:
    k = ClusterK8s()
    return World(k, with_list_active(t4.leases_of(k)), MemStore(), Alerts(), Alerts(), [])


BOTH_ORGS = f"{t4.ORG},{t4.OTHER_ORG}"


def run_sweep_cli(
    k,
    *extra,
    store=None,
    leases="same",
    env=None,
    contexts=("kind-x",),
    bind=BOTH_ORGS,
    by_context=None,
):
    worker.KUBECTL_FACTORY = (lambda context: k) if by_context is None else by_context.__getitem__
    worker.BYOC_CONTROLS = t4.Controls()
    worker.BYOC_JOB_LEASES = (
        (lambda environ, org: with_list_active(t4.leases_of(k))) if leases == "same" else leases
    )
    worker.BYOC_IDENTITY_KEY = lambda environ: t4.IDENTITY_KEY
    store = store or MemStore()
    stores = []

    def factory(environ, org, scope):
        stores.append((org, scope))
        return store

    worker.RECONCILIATION_STORE = factory
    sleeps = []

    async def record(seconds):
        sleeps.append(seconds)

    worker.SWEEP_SLEEP = record
    worker.VERIFIED_SLEEP = _no_sleep
    out, err = io.StringIO(), io.StringIO()
    flags = [a for c in contexts for a in ("--context", c)]
    if bind is not None:
        flags += [a for c in contexts for a in ("--bind", f"{c}={bind}")]
    argv = ["byoc-kubernetes", "sweep", *flags, *extra]
    with redirect_stdout(out), redirect_stderr(err):
        rc = worker.main(argv, env=env or {})
    lines = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
    events = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
    return rc, lines, events, sleeps, stores, store


def scope_counts(line: dict, index: int = 0) -> dict:
    scopes = line.get("scopes") or []
    return scopes[index]["counts"] if len(scopes) > index else {}


CLI_SAVED = (
    "KUBECTL_FACTORY",
    "BYOC_CONTROLS",
    "BYOC_JOB_LEASES",
    "BYOC_IDENTITY_KEY",
    "RECONCILIATION_STORE",
    "SWEEP_SLEEP",
    "VERIFIED_SLEEP",
)


def section_e() -> None:
    saved = {n: getattr(worker, n) for n in CLI_SAVED}
    try:
        w = cluster_world()
        mine = job(w)
        rc, lines, *_ = run_sweep_cli(w.k)
        check(
            "E1",
            f"one pass over the configured cluster, its bound namespace swept: an active lease is "
            f"in_use, exit 0, one pass line and a summary ({rc})",
            rc == 0
            and len(lines) == 2
            and lines[0]["status"] == "SWEPT"
            and [
                (x["organization_id"], x["project_id"], x["scope_digest"])
                for x in lines[0]["scopes"]
            ]
            == [(t4.ORG, t4.PROJ, LIVE)]
            and scope_counts(lines[0])["in_use"] == 1
            and lines[1]["status"] == "SWEEP_RUN"
            and lines[1]["passes"] == 1
            and lines[1]["passes_needing_attention"] == 0
            and lines[1]["last"] == lines[0],
        )
        release(w, mine)
        rc, lines, events, sleeps, stores, store = run_sweep_cli(
            w.k, "--passes", "3", "--every", "60"
        )
        check(
            "E2",
            "three passes 60 s apart: the orphan cleared on the first, nothing on the next two",
            rc == 0
            and sleeps == [60.0, 60.0]
            and [scope_counts(line)["orphan_cleared"] for line in lines[:3]] == [1, 0, 0]
            and mine.job_name not in w.k.jobs,
        )
        check(
            "E3",
            "the reconciliation store is bound to the scope's organization and LIVE scope digest",
            stores and all(x == (uuid.UUID(t4.ORG), LIVE) for x in stores),
        )
        w = cluster_world()
        mine = job(w)
        gone(w, mine)
        rc, lines, *_ = run_sweep_cli(w.k, "--passes", "2", "--every", "10")
        check(
            "E3b",
            "the loop carries each scope's absent leases to the next pass: an hour-old lease with "
            "no Job is reported on pass 1 and released on pass 2",
            rc == 0
            and scope_counts(lines[0])["lease_without_resource"] == 1
            and scope_counts(lines[1])["stale_lease_cleared"] == 1
            and w.leases.rows[mine.lease_record_id].state == "released",
        )
        check("E4", "the default cadence is Section 70.3's 60 s", sw.DEFAULT_EVERY_SECONDS == 60.0)
        for marker, why in (
            ("error: You must be logged in to the server (Unauthorized)", "a rejected credential"),
            ("Error from server (Forbidden): namespaces is forbidden", "RBAC revoked"),
        ):
            w = cluster_world()
            job(w)
            w.k.fail["namespaces"] = t4.R(1, "", marker)
            rc, lines, events, *_ = run_sweep_cli(w.k)
            alerts = [e for e in events if e.get("event") == "sweeper_alert"]
            check(
                "E5",
                f"{why} at discovery: exit 3, the cluster BLOCKED, one credentials_lost "
                "sweeper_alert with no organization named",
                rc == 3
                and lines[0]["status"] == "BLOCKED"
                and lines[0]["blocked_clusters"] == 1
                and not lines[0]["scopes"]
                and [a["code"] for a in alerts] == ["credentials_lost"]
                and "organization_id" not in alerts[0],
            )
        w = cluster_world()
        job(w)
        rc, lines, events, *_ = run_sweep_cli(w.k, leases=lambda environ, org: None)
        check(
            "E6",
            "no database: the scope's pass is BLOCKED lease_store_unavailable with its alert, exit 3",
            rc == 3
            and lines[0]["scopes"][0]["status"] == "BLOCKED"
            and lines[0]["scopes"][0]["code"] == "lease_store_unavailable"
            and any(e.get("code") == "lease_store_unavailable" for e in events),
        )
        w = cluster_world()
        mine = job(w)
        release(w, mine)
        w.k.delete_keeps = True
        rc, lines, events, *_ = run_sweep_cli(w.k, "--max-attempts", "1")
        check(
            "E7",
            "an orphan that will not die, one attempt: exit 3 and FTF-0808's reconciliation_alert",
            rc == 3
            and scope_counts(lines[0])["orphan_unresolved"] == 1
            and lines[0]["scopes"][0]["terminations"][0]["attempts"] == 1
            and any(e.get("event") == "reconciliation_alert" for e in events),
        )
        check(
            "E8",
            "progress events are content-free log events; a finding's lease id is its job id",
            all(
                set(e) <= {"event", "level", "message_code", "request_id", "job_id"}
                for e in events
                if e.get("event") == "log"
            )
            and any(
                e.get("message_code") == "sweeper_sweep_finding"
                and e.get("job_id") == mine.lease_id
                for e in events
            ),
        )
        for argv, why in (
            (("--every", "9.9"), "a cadence under 10 s"),
            (("--every", "3600.1"), "a cadence over an hour"),
            (("--passes", "0"), "zero passes"),
            (("--max-attempts", "0"), "zero attempts"),
            (("--max-attempts", str(vt.DEFAULT_MAX_ATTEMPTS + 1)), "raising the attempts"),
        ):
            rc, lines, *_ = run_sweep_cli(ClusterK8s(), *argv)
            check("E9", f"{why} is a usage error (exit 2)", rc == 2 and not lines)
        saved_max = sw.MAX_PASSES
        sw.MAX_PASSES = 2
        try:
            rc_ok, *_ = run_sweep_cli(ClusterK8s(), "--passes", "2", "--every", "10")
            rc_bad, *_ = run_sweep_cli(ClusterK8s(), "--passes", "3", "--every", "10")
        finally:
            sw.MAX_PASSES = saved_max
        rc_lo, *_ = run_sweep_cli(ClusterK8s(), "--every", "10")
        rc_hi, *_ = run_sweep_cli(ClusterK8s(), "--every", "3600")
        check(
            "E9b",
            "the bounds are inclusive: 10 s, 3600 s and exactly MAX_PASSES run",
            (rc_ok, rc_bad, rc_lo, rc_hi) == (0, 2, 0, 0),
        )
        rc, lines, events, *_ = run_sweep_cli(ClusterK8s(), contexts=())
        check(
            "E10",
            "no cluster configured (no --context, no SOVRA_SWEEP_CONTEXTS): exit 3, BLOCKED with "
            "one cluster_contexts_not_configured alert",
            rc == 3
            and lines[0]["status"] == "BLOCKED"
            and [e.get("code") for e in events if e.get("event") == "sweeper_alert"]
            == ["cluster_contexts_not_configured"],
        )
        w = cluster_world()
        job(w)
        rc, lines, *_ = run_sweep_cli(
            w.k,
            contexts=(),
            env={
                worker.SWEEP_CONTEXTS_ENV: " kind-x , ",
                worker.SWEEP_BINDINGS_ENV: f" kind-x={t4.ORG} ; ",
            },
        )
        check(
            "E10b",
            "SOVRA_SWEEP_CONTEXTS configures the clusters when no --context is given",
            rc == 0 and scope_counts(lines[0])["in_use"] == 1,
        )
        for contexts, why in (
            (("bad context",), "a malformed context"),
            (("a", "a"), "a context twice"),
        ):
            rc, lines, *_ = run_sweep_cli(ClusterK8s(), contexts=contexts)
            check("E10c", f"{why} is a usage error", rc == 2 and not lines)

        def unbuildable(environ, org):
            raise RuntimeError("Could not parse SQLAlchemy URL")

        w = cluster_world()
        job(w)
        rc, lines, events, *_ = run_sweep_cli(w.k, leases=unbuildable)
        check(
            "E11",
            "a lease store that cannot be built (malformed database URL): exit 3 with the "
            "lease_store_unavailable alert, never a bare traceback",
            rc == 3
            and lines[0]["scopes"][0]["code"] == "lease_store_unavailable"
            and any(e.get("code") == "lease_store_unavailable" for e in events),
        )
        out = Path(tempfile.mkdtemp()) / "evidence.json"
        w = cluster_world()
        job(w)
        rc, lines, *_ = run_sweep_cli(w.k, "--evidence-out", str(out))
        check(
            "E12",
            "--evidence-out holds exactly the summary line",
            rc == 0 and json.loads(out.read_text()) == lines[-1],
        )
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)


# --- I: cluster-level discovery (Control-plane ruling, option C) ---------------------------------


class Target:
    def __init__(self, k, key=t4.IDENTITY_KEY, orgs=(t4.ORG, t4.OTHER_ORG)) -> None:
        self.k, self.key = k, key
        self.organizations = frozenset(orgs)

    def discover(self):
        return bk.discover_sweep_scopes(self.k)

    def provider_for(self, binding, leases):
        return bk.BYOCKubernetesProvider(
            kubectl=self.k,
            organization_id=binding.organization_id,
            project_id=binding.project_id,
            namespace=binding.namespace,
            controls=t4.Controls(),
            job_leases=leases,
            identity_key=self.key,
        )


def clusters(w: World, *targets, leases_for=None, store_for=None, absent=None, alerts=None):
    return asyncio.run(
        sw.sweep_clusters(
            tuple(targets) or (Target(w.k),),
            request_id="sweep-req-c",
            leases_for=leases_for or (lambda org: w.leases),
            store_for=store_for or (lambda org, live: w.store),
            adapt=vt.adapt_byoc_provider,
            alerts=alerts or w.alerts,
            termination_alerts=w.termination_alerts,
            sleep=_no_sleep,
            previously_absent=absent,
            now=lambda: NOW,
        )
    )


def namespace(name, org=None, project=None) -> dict:
    labels = {}
    if org is not None:
        labels[bk.ORGANIZATION_LABEL] = org
    if project is not None:
        labels[bk.PROJECT_LABEL] = project
    return {"metadata": {"name": name, "uid": f"uid-{name}", "labels": labels}}


def section_i() -> None:
    w = cluster_world()
    found = bk.discover_sweep_scopes(w.k)
    check(
        "I1",
        "discovery: the bound namespace is one scope (org, project, namespace) with the live "
        "kube-system UID and the provider's own scope digest",
        isinstance(found, bk.SweepDiscovery)
        and found.bindings == (bk.SweepBinding(t4.ORG, t4.PROJ, t4.NS),)
        and found.kube_system_uid == "ks-uid"
        and found.scope_digest(found.bindings[0]) == LIVE
        and (found.invalid_namespaces, found.unbound_job_namespaces, found.conflicting_jobs)
        == (0, 0, 0),
    )
    w.k.extra_namespaces = [
        namespace("no-project", org=t4.ORG),
        namespace("upper", org=t4.ORG.upper().replace("1", "A"), project=t4.PROJ),
        namespace("bad-project", org=t4.ORG, project="not-a-uuid"),
    ]
    mine = job(w)
    stray = json.loads(json.dumps(job_named(w, mine)))
    stray["metadata"].update(name="sovra-job-stray", namespace="no-project")
    w.k.jobs["sovra-job-stray"] = stray
    elsewhere = json.loads(json.dumps(job_named(w, mine)))
    elsewhere["metadata"].update(name="sovra-job-elsewhere", namespace="unlabelled")
    w.k.jobs["sovra-job-elsewhere"] = elsewhere
    clash = json.loads(json.dumps(job_named(w, mine)))
    clash["metadata"]["name"] = "sovra-job-clash"
    clash["metadata"]["labels"][bk.PROJECT_LABEL] = t4.OTHER_PROJ
    w.k.jobs["sovra-job-clash"] = clash
    release(w, mine)
    result = clusters(w)
    codes = sorted(result.alerts)
    check(
        "I2",
        f"invalid bindings, Factory Jobs in unbound namespaces and a Job whose labels conflict with "
        f"its namespace are alerted and never touched ({codes})",
        codes
        == sorted(
            ["namespace_binding_invalid"] * 3
            + ["unbound_factory_jobs"] * 2
            + ["namespace_binding_conflict"]
        )
        and all(
            n in w.k.jobs for n in ("sovra-job-stray", "sovra-job-elsewhere", "sovra-job-clash")
        )
        and [s.result.counts()["orphan_cleared"] for s in result.scopes] == [1]
        and len(result.scopes) == 1,
    )
    # Ruling 3's proof: a namespace labelled with a FOREIGN organization holding this
    # organization's signed Job (relabelled to the foreign org): its pass finds it unowned.
    w = cluster_world()
    mine = job(w)
    release(w, mine)
    w.k.extra_namespaces = [namespace("foreign-ns", org=t4.OTHER_ORG, project=t4.PROJ)]
    moved = job_named(w, mine)
    moved["metadata"]["namespace"] = "foreign-ns"
    moved["metadata"]["labels"][bk.ORGANIZATION_LABEL] = t4.OTHER_ORG
    other_leases = with_list_active(t4.JobLeases())
    result = clusters(w, leases_for=lambda org: w.leases if org == t4.ORG else other_leases)
    foreign = [s for s in result.scopes if s.organization_id == t4.OTHER_ORG]
    check(
        "I3",
        "a namespace labelled with a foreign organization containing another organization's signed "
        "Job: the foreign pass reports it unowned, nothing is deleted",
        len(foreign) == 1
        and foreign[0].result.counts()["unowned"] == 1
        and mine.job_name in w.k.jobs
        and not deletes(w),
    )
    # Each organization's scope uses that organization's own stores.
    w = cluster_world()
    w.k.extra_namespaces = [namespace("ns-b", org=t4.OTHER_ORG, project=t4.OTHER_PROJ)]
    asked, stored = [], []
    clusters(
        w,
        leases_for=lambda org: asked.append(org) or w.leases,
        store_for=lambda org, live: stored.append((org, live)) or w.store,
    )
    check(
        "I4",
        "one lease store per organization, each store bound to its organization and scope",
        sorted(asked) == sorted([t4.ORG, t4.OTHER_ORG])
        and sorted(stored)
        == sorted(
            [
                (t4.ORG, LIVE),
                (t4.OTHER_ORG, vt.scope_digest("byoc_kubernetes", "ks-uid", "ns-b")),
            ]
        ),
    )
    # Ruling 5: an active lease whose scope matches no live scope of any configured cluster.
    w = cluster_world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest="e" * 64
    )
    gone(w, mine)
    result = clusters(w, absent={LIVE: frozenset({mine.lease_id})})
    check(
        "I5",
        "a lease of an unknown scope: reported and alerted lease_scope_unknown (reconciliation "
        "required), never released",
        result.unknown_scope_leases == (mine.lease_id,)
        and "lease_scope_unknown" in result.alerts
        and w.leases.rows[mine.lease_record_id].state == "active"
        and result.needs_attention,
    )
    blocked_k = ClusterK8s()
    blocked_k.fail["namespaces"] = t4.R(1, "", "The connection to the server was refused")
    result = clusters(w, Target(w.k), Target(blocked_k))
    check(
        "I6",
        "with any configured cluster unreadable, no lease is called unknown-scope (its scopes are "
        "missing): the cluster is BLOCKED and alerted instead",
        result.blocked_clusters == 1
        and not result.unknown_scope_leases
        and "cluster_unreachable" in result.alerts
        and len(result.scopes) == 1,
    )
    w = cluster_world()
    result = clusters(w, Target(w.k, key=None))
    check(
        "I7",
        "no identity key: every scope's pass is BLOCKED identity_key_not_configured with its alert",
        [s.result.code for s in result.scopes] == ["identity_key_not_configured"],
    )
    for fail, why in (
        (("all-jobs", t4.R(0, "[]", "")), "a Job list that is not an object"),
        (("namespaces", t4.R(0, json.dumps({"items": {}}), "")), "a namespace list without items"),
        (("kube-system", t4.R(0, json.dumps({"metadata": {"uid": ""}}), "")), "no kube-system uid"),
    ):
        k = ClusterK8s()
        k.fail[fail[0]] = fail[1]
        got = bk.discover_sweep_scopes(k)
        check(
            "I8",
            f"{why}: discovery BLOCKED cluster_unreachable",
            getattr(got, "code", None) == "cluster_unreachable",
        )
    k = ClusterK8s()
    k.extra_namespaces = [
        namespace(f"n{i}", org=t4.ORG, project=t4.PROJ) for i in range(bk.MAX_SWEEP_NAMESPACES)
    ]
    over = bk.discover_sweep_scopes(k)
    k.extra_namespaces.pop()
    at_cap = bk.discover_sweep_scopes(k)
    check(
        "I9",
        "more namespaces than the cap is BLOCKED; exactly the cap is read",
        getattr(over, "code", None) == "job_state_unknown"
        and isinstance(at_cap, bk.SweepDiscovery)
        and len(at_cap.bindings) == bk.MAX_SWEEP_NAMESPACES,
    )
    w = cluster_world()
    result = clusters(w, alerts=Alerts(fail=True), leases_for=lambda org: None)
    check(
        "I10",
        "the cluster result: status, scopes, counts and an undeliverable alert counted",
        result.to_dict()["status"] == "SWEPT"
        and result.to_dict()["scopes"][0]["scope_digest"] == LIVE
        and result.scopes[0].result.alerts_undelivered == 1
        and result.needs_attention,
    )
    result = asyncio.run(
        sw.sweep_clusters(
            (),
            request_id="r",
            leases_for=lambda org: None,
            store_for=lambda org, live: None,
            adapt=vt.adapt_byoc_provider,
            alerts=w.alerts,
            termination_alerts=w.termination_alerts,
        )
    )
    check(
        "I11",
        "no cluster: BLOCKED with the cluster_contexts_not_configured alert",
        result.blocked_clusters == 1 and result.alerts == ("cluster_contexts_not_configured",),
    )


# --- F: fault injection --------------------------------------------------------------------------------


def _mutant(old: str, new: str):
    source = (ROOT / "workers" / "training" / "orphan_resource_sweeper.py").read_text()
    assert source.count(old) == 1, old
    spec = importlib.util.spec_from_loader("sweeper_mutant", loader=None)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sweeper_mutant"] = mod
    exec(compile(source.replace(old, new), "sweeper_mutant", "exec"), mod.__dict__)
    return mod


def section_f() -> None:
    # 1. Ignore the signature: the lookalike (A5) would be deleted.
    m = _mutant(
        "if not job.signed or job.lease_id is None or job.lease_record_id is None:",
        "if job.lease_id is None:",
    )
    w = world()
    mine = job(w)
    release(w, mine)
    other_key = t4.provider(w.k)
    other_key._identity_key = bytes(range(1, 33))
    result = sweep(w, provider=other_key, sweeper=m)
    check(
        "F1",
        "fault: the signature check removed -> an unsigned Job is no longer 'unowned' (A6 turns red)",
        classes(result) != ["unowned"],
    )
    # 2. Ignore the scope digest: another scope's lease would be terminated (A8 red).
    m = _mutant(
        '    if (digest,) != (live,):\n        return "scope_mismatch"\n',
        "",
    )
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], state="released", scope_digest="0" * 64
    )
    result = sweep(w, sweeper=m)
    check(
        "F2",
        "fault: the scope check removed -> the other-scope Job is deleted (A8 turns red)",
        classes(result) != ["scope_mismatch"] and deletes(w),
    )
    # 3. An unreadable inventory treated as empty: lost credentials become a silent skip.
    m = _mutant(
        '        return await blocked(_INVENTORY_ALERTS.get(str(code), "inventory_unreadable"))',
        '        return SweepResult(status=SWEPT, code="swept")',
    )
    w = world()
    w.k.fail["jobs"] = t4.R(1, "", "error: You must be logged in to the server (Unauthorized)")
    result = sweep(w, sweeper=m)
    check(
        "F3",
        "fault: the blocked inventory swallowed -> no alert (B1 turns red)",
        not w.alerts.raised and result.status == "SWEPT",
    )
    # 4. The alert dropped from blocked(): B1-B10 lose their alert.
    m = _mutant(
        '        await alert(code)\n        emit("sweep_blocked"', '        emit("sweep_blocked"'
    )
    w = world()
    result = sweep(w, leases=None, sweeper=m)
    check(
        "F4",
        "fault: blocked() without its alert -> no alert raised (B6 turns red)",
        not w.alerts.raised,
    )
    # 5. The grace period removed: a lease seconds old with no Job is released (G3 red).
    m = _mutant(
        "and (reference - acquired).total_seconds() >= LEASE_GRACE_SECONDS",
        "and True",
    )
    w = world()
    mine = job(w)
    w.leases.acquired[mine.lease_record_id] = NOW - timedelta(seconds=5)
    gone(w, mine)
    sweep(w, sweeper=m, absent=frozenset({mine.lease_id}))
    check(
        "F5",
        "fault: the grace period removed -> a 5 s old lease is released (G3 turns red)",
        w.leases.rows[mine.lease_record_id].state == "released",
    )
    # 6. The two-pass rule removed: a lease absent once is released (G1 red).
    m = _mutant("if not old or previously_absent.isdisjoint((lease_id,)):", "if not old:")
    w = world()
    mine = job(w)
    gone(w, mine)
    sweep(w, sweeper=m)
    check(
        "F6",
        "fault: the two-consecutive-passes rule removed -> released on first sight (G1 turns red)",
        w.leases.rows[mine.lease_record_id].state == "released",
    )
    # 7. The per-attempt authority guard removed: a lease superseding the orphan's between the
    # pass's read and the delete no longer stops the delete (A16b red).
    m = _mutant("guard = _AuthorityGuard(port, leases, job.lease_record_id, live)", "guard = port")
    w = world()
    mine = job(w)
    release(w, mine)
    w.leases.find = superseded_after_first_read(w.leases.find)
    sweep(w, sweeper=m)
    check(
        "F7",
        "fault: the authority guard removed -> the Job of a superseding lease is deleted (A16b red)",
        mine.job_name not in w.k.jobs,
    )
    # 8. The no-delete guard made to delete: J1 turns red.
    m = _mutant(
        "        reading = await self._port.inventory(lease_id)\n        if reading.kind is vt.InventoryKind.PRESENT:",
        "        return await self._port.terminate(lease_id)\n        reading = await self._port.inventory(lease_id)\n        if reading.kind is vt.InventoryKind.PRESENT:",
    )
    check(
        "F8",
        "fault: the no-delete guard calls the provider's terminate -> J1 turns red",
        section_j(sweeper=m) == [False],
    )
    # 9. Unknown scope by digest only (round 2, B2): J2's rebound namespace is missed.
    m = _mutant(
        "            if digest is not None and (org, digest) not in live_scopes:",
        "            if digest is not None and digest not in {d for _o, d in live_scopes}:",
    )
    w = cluster_world()
    w.k.extra_namespaces = [namespace("ns2", org=t4.OTHER_ORG, project=t4.PROJ)]
    ns2 = vt.scope_digest("byoc_kubernetes", "ks-uid", "ns2")
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest=ns2
    )
    other_leases = with_list_active(t4.JobLeases())
    result = asyncio.run(
        m.sweep_clusters(
            (Target(w.k),),
            request_id="r",
            leases_for=lambda org: w.leases if org == t4.ORG else other_leases,
            store_for=lambda org, live: w.store,
            adapt=vt.adapt_byoc_provider,
            alerts=w.alerts,
            termination_alerts=w.termination_alerts,
            sleep=_no_sleep,
            now=lambda: NOW,
        )
    )
    check(
        "F9",
        "fault: unknown scope judged by digest alone -> the rebound namespace's lease is missed",
        not result.unknown_scope_leases,
    )


# --- G: active leases with no Job, and unfinished records (Control-plane rulings 3, 4, 9) -----------


def gone(w: World, lease) -> None:
    """The Job removed out of band (no Job, no pod of its lease is left)."""
    w.k.jobs.pop(lease.job_name)
    w.k.pods = [
        p for p in w.k.pods if p["metadata"]["labels"].get(bk.LEASE_LABEL) != lease.lease_id
    ]


def section_g() -> None:
    w = world()
    mine = job(w)
    gone(w, mine)
    first = sweep(w)
    check(
        "G1",
        "an old active lease with no Job, seen once: reported lease_without_resource, untouched, "
        "remembered for the next pass",
        classes(first) == ["lease_without_resource"]
        and w.leases.rows[mine.lease_record_id].state == "active"
        and first.absent_leases == frozenset({mine.lease_id})
        and not first.needs_attention,
    )
    second = sweep(w, absent=first.absent_leases)
    record = w.store.rows.get(f"{t4.ORG}/{mine.lease_id}/{mine.lease_id}")
    check(
        "G2",
        "absent on two consecutive passes and past the grace period: FTF-0808 verifies it absent "
        "in its own scope, the provider releases the lease, the record is CLEARED",
        classes(second) == ["stale_lease_cleared"]
        and w.leases.rows[mine.lease_record_id].state == "released"
        and record is not None
        and record.state == "CLEARED"
        and not second.absent_leases,
    )
    # The provision race: a lease seconds old with no Job yet survives any number of passes.
    w = world()
    mine = job(w)
    w.leases.acquired[mine.lease_record_id] = NOW - timedelta(seconds=5)
    gone(w, mine)
    absent = frozenset()
    for _ in range(3):
        result = sweep(w, absent=absent)
        absent = result.absent_leases
    check(
        "G3",
        "a lease 5 s old with no Job yet (provision race): reported on every pass, never released",
        classes(result) == ["lease_without_resource"]
        and w.leases.rows[mine.lease_record_id].state == "active"
        and not w.store.rows,
    )
    w.leases.acquired[mine.lease_record_id] = NOW - timedelta(seconds=sw.LEASE_GRACE_SECONDS - 1)
    result = sweep(w, absent=absent)
    check(
        "G3b",
        "one second inside the grace period: still untouched",
        classes(result) == ["lease_without_resource"]
        and w.leases.rows[mine.lease_record_id].state == "active",
    )
    w.leases.acquired[mine.lease_record_id] = None
    result = sweep(w, absent=absent)
    check(
        "G3c",
        "an unknown acquisition time is never old: untouched",
        classes(result) == ["lease_without_resource"]
        and w.leases.rows[mine.lease_record_id].state == "active",
    )
    # Absent now but not on the previous pass (the Job vanished between passes): reported only.
    w = world()
    mine = job(w)
    first = sweep(w)
    gone(w, mine)
    second = sweep(w, absent=first.absent_leases)
    check(
        "G4",
        "an old lease absent for the first time (present on the previous pass): reported only",
        classes(first) == ["in_use"]
        and classes(second) == ["lease_without_resource"]
        and w.leases.rows[mine.lease_record_id].state == "active",
    )
    # Another scope's lease is that scope's business: not reported, never released here.
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest="1" * 64
    )
    gone(w, mine)
    result = sweep(w, absent=frozenset({mine.lease_id}))
    check(
        "G5",
        "an old active lease of another scope with no Job here: not judged by this pass",
        not result.findings and w.leases.rows[mine.lease_record_id].state == "active",
    )
    # A pre-0054 active lease (no scope) with no Job: reported and alerted, never released.
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest=None
    )
    gone(w, mine)
    result = sweep(w, absent=frozenset({mine.lease_id}))
    check(
        "G6",
        "an unscoped active lease with no Job: scope_unverified, one lease_scope_unverified alert, "
        "never released",
        classes(result) == ["scope_unverified"]
        and [a.code for a in w.alerts.raised] == ["lease_scope_unverified"]
        and w.leases.rows[mine.lease_record_id].state == "active",
    )
    # The same unscoped lease WITH its Job: one finding and one alert, not two.
    w = world()
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest=None
    )
    result = sweep(w)
    check(
        "G7",
        "an unscoped lease whose Job is listed: one scope_unverified finding, one alert, untouched",
        classes(result) == ["scope_unverified"]
        and [a.code for a in w.alerts.raised] == ["lease_scope_unverified"]
        and not deletes(w),
    )
    # A Job carrying the lease label but no valid signature keeps the lease "present".
    w = world()
    mine = job(w)
    job_named(w, mine)["metadata"]["annotations"].pop(bk.IDENTITY_ANNOTATION)
    result = sweep(w, absent=frozenset({mine.lease_id}))
    check(
        "G8",
        "a lease whose (unsigned) Job is still listed is never treated as without its Job",
        classes(result) == ["unowned"] and w.leases.rows[mine.lease_record_id].state == "active",
    )

    # Ruling 9: a pass that dies between delete and verify -> the next pass finishes the record.
    w = world()
    mine = job(w)
    release(w, mine)
    w.k.delete_keeps = True
    first = sweep(w)
    key = f"{t4.ORG}/{mine.lease_id}/{mine.lease_id}"
    w.k.delete_keeps = False
    gone(w, mine)  # the Job's finalizer is lifted later; it is no longer listed
    second = sweep(w)
    check(
        "G9",
        "an unfinished record whose Job is no longer listed is worked to CLEARED by the next pass",
        classes(first) == ["orphan_unresolved"]
        and classes(second) == ["orphan_cleared"]
        and w.store.rows[key].state == "CLEARED",
    )
    w = world()
    mine = job(w)
    release(w, mine)
    gone(w, mine)
    key2 = f"{t4.ORG}/job-x/{mine.lease_id}"
    w.store.rows[key2] = vt.ReconciliationRecord(
        key2,
        t4.ORG,
        t4.PROJ,
        "job-x",
        mine.lease_id,
        "byoc_kubernetes",
        "TERMINATING",
        0,
        "intent",
        True,
        "r",
    )
    result = sweep(w)
    check(
        "G10",
        "a TERMINATING record left by a crashed run (its own job id) is resumed and CLEARED",
        classes(result) == ["orphan_cleared"] and w.store.rows[key2].state == "CLEARED",
    )
    w = world()
    other = vt.ReconciliationRecord(
        "k-other",
        t4.ORG,
        t4.OTHER_PROJ,
        "job-y",
        str(uuid.uuid4()),
        "byoc_kubernetes",
        "RECONCILIATION_REQUIRED",
        3,
        "attempts_exhausted",
        True,
        "r",
    )
    w.store.rows["k-other"] = other
    result = sweep(w)
    check(
        "G11",
        "another project's open record is left to that project's pass",
        not result.findings and w.store.rows["k-other"].state == "RECONCILIATION_REQUIRED",
    )
    w = world()
    mine = job(w)
    key3 = f"{t4.ORG}/job-z/{mine.lease_id}"
    w.store.rows[key3] = vt.ReconciliationRecord(
        key3,
        t4.ORG,
        t4.PROJ,
        "job-z",
        mine.lease_id,
        "byoc_kubernetes",
        "RECONCILIATION_REQUIRED",
        3,
        "attempts_exhausted",
        True,
        "r",
    )
    result = sweep(w)
    check(
        "G12",
        "an open record whose Job is still listed (lease active) is not re-driven: the Job stays",
        classes(result) == ["in_use"] and not deletes(w),
    )

    def broken_list():
        raise RuntimeError("db down")

    w = world()
    w.leases.list_active = broken_list
    result = sweep(w)
    check(
        "G13",
        "active leases that cannot be listed: BLOCKED lease_store_unavailable + alert",
        (result.status, result.code) == ("BLOCKED", "lease_store_unavailable")
        and [a.code for a in w.alerts.raised] == ["lease_store_unavailable"],
    )
    w = world()
    w.leases.list_active = lambda: [object()] * (sw.MAX_ACTIVE_LEASES + 1)
    result = sweep(w)
    check("G14", "an oversized lease list is BLOCKED, never cut", result.status == "BLOCKED")
    w = world()
    w.store.list_open = None
    del w.store.list_open
    result = sweep(
        w, store=lambda live: types.SimpleNamespace(read=w.store.read, write=w.store.write)
    )
    check(
        "G15",
        "a reconciliation store that cannot list open records: BLOCKED + alert",
        (result.status, result.code) == ("BLOCKED", "reconciliation_store_unavailable"),
    )


# --- H: the two read-only listings the sweeper adds (no schema change) -----------------------------


def _load_task(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / "tasks" / file)
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


def section_h() -> None:
    sys.path.insert(0, str(ROOT / "apps" / "api"))
    import workers.training.device_lease_binding as dlb
    import workers.training.reconciliation_binding as rcb

    import app.compute.device_lease_store as dls
    import app.compute.reconciliation_store as rcs

    # list_active_job_leases / SqlJobLeaseStore.list_active on FTF-0803-P2's SQLite world.
    t2 = t4._load_0803_p2()
    stack = contextlib.ExitStack()
    w = stack.enter_context(t4.job_world(t2))
    try:

        @contextlib.contextmanager
        def scoped(factory, ctx):
            try:
                yield w.session
                w.session.commit()
            except BaseException:
                w.session.rollback()
                raise

        saved = dlb.tenant_scoped_session_for
        dlb.tenant_scoped_session_for = scoped
        try:
            org = dlb.SqlJobLeaseStore(lambda: w.session, t2.ORG1, request_id="req-h")
            other = dlb.SqlJobLeaseStore(lambda: w.session, t2.ORG2, request_id="req-h2")
            a, _ = org.acquire("holder-a", "res-a", "a" * 64)
            b, _ = org.acquire("holder-b", "res-b", None)
            c, _ = org.acquire("holder-c", "res-c", "c" * 64)
            org.release(
                uuid.UUID(c.lease_record_id), holder_ref=c.holder_ref, fencing_epoch=c.fencing_epoch
            )
            other.acquire("holder-o", "res-o", "a" * 64)
            listed = org.list_active()
            check(
                "H1",
                "list_active: this organization's ACTIVE byoc leases only, in epoch order, with "
                "record id, resource, state, scope and acquisition time",
                [(r.resource_id, r.state, r.scope_digest) for r in listed]
                == [("res-a", "active", "a" * 64), ("res-b", "active", None)]
                and [r.lease_record_id for r in listed] == [a.lease_record_id, b.lease_record_id]
                and all(r.acquired_at is not None for r in listed)
                and isinstance(listed[0], dlb.ActiveJobLeaseRow),
            )
            check(
                "H2",
                "another organization's list holds only its own lease",
                [r.resource_id for r in other.list_active()] == ["res-o"],
            )
            w.session.add(
                dls.ComputeDeviceLease(
                    id=uuid.uuid4(),
                    organization_id=t2.ORG1,
                    provider="local_nvidia",
                    device_uuid="GPU-h",
                    device_index=0,
                    device_name="x",
                    device_memory_total_bytes=2,
                    holder_ref="holder-local",
                    min_vram_bytes=1,
                    state="active",
                    created_by="t",
                )
            )
            w.session.commit()
            check(
                "H3",
                "a local_nvidia device lease is never listed as a job lease",
                [r.resource_id for r in org.list_active()] == ["res-a", "res-b"],
            )
            for i in range(dls.MAX_LISTED_JOB_LEASES + 1):
                org.acquire(f"holder-{i}", f"res-{i}", "a" * 64)
            check(
                "H4",
                "the listing is bounded at the cap plus one (the sweeper refuses a cut list)",
                len(org.list_active()) == dls.MAX_LISTED_JOB_LEASES + 1
                and len(
                    dls.list_active_job_leases(
                        w.session, t2.store.TenantContext(organization_id=t2.ORG1)
                    )
                )
                == dls.MAX_LISTED_JOB_LEASES + 1,
            )
        finally:
            dlb.tenant_scoped_session_for = saved
    finally:
        stack.close()

    # list_open_records / SqlReconciliationStore.list_open on FTF-0808-P2's SQLite world.
    t8 = _load_task("t0808p2_for_0809", "test_ftf_0808_p2.py")
    byoc = vt.scope_digest("byoc_kubernetes", "ks-uid", "ns")
    with t8.world() as w8:
        store = w8.store(scope=byoc)

        def values(ctx, job, provider, state, digest):
            return rcs.RecordValues(
                record_key=f"{ctx.organization_id}/{job}/{t8.LEASE}",
                project_id=t8.PROJ,
                job_id=job,
                lease_id=t8.LEASE,
                provider=provider,
                scope_digest=digest,
                state=state,
                attempts=0 if state == "TERMINATING" else 1,
                last_code={"TERMINATING": "intent", "CLEARED": "verified_absent"}.get(
                    state, "attempts_exhausted"
                ),
                pending_charges_open=state != "CLEARED",
                request_id="r",
            )

        session = w8.factory()
        for job, provider, state, digest in (
            ("job-k1", "byoc_kubernetes", "TERMINATING", byoc),
            ("job-k2", "byoc_kubernetes", "RECONCILIATION_REQUIRED", byoc),
            ("job-k3", "byoc_kubernetes", "CLEARED", byoc),
            ("job-k4", "local_nvidia", "TERMINATING", byoc),
            ("job-k5", "byoc_kubernetes", "TERMINATING", "f" * 64),
        ):
            rcs.insert_record(
                session, t8.CTX, t8.ACTOR, values(t8.CTX, job, provider, state, digest)
            )
            session.commit()
        rcs.insert_record(
            session,
            t8.CTX2,
            t8.ACTOR,
            values(t8.CTX2, "job-k6", "byoc_kubernetes", "TERMINATING", byoc),
        )
        session.commit()
        session.close()
        got = asyncio.run(store.list_open("byoc_kubernetes"))
        check(
            "H5",
            "list_open: this organization's unfinished records of this provider AND this scope "
            "only (no CLEARED, no other provider, scope or organization), oldest first, mapped "
            "to FTF-0808 records",
            [r.job_id for r in got] == ["job-k1", "job-k2"]
            and all(isinstance(r, vt.ReconciliationRecord) for r in got)
            and [r.state for r in got] == ["TERMINATING", "RECONCILIATION_REQUIRED"],
        )
        for bad in (("aws", byoc), ("byoc_kubernetes", "nothex"), ("byoc_kubernetes", 5)):
            try:
                rcs.list_open_records(w8.factory(), t8.CTX, *bad)
                refused = False
            except rcs.ReconciliationRecordError as exc:
                refused = exc.code == "invalid_request"
            check("H6", f"list_open_records refuses {bad!r}", refused)
        session = w8.factory()
        for i in range(rcs.MAX_LISTED_RECORDS + 1):
            rcs.insert_record(
                session,
                t8.CTX,
                t8.ACTOR,
                values(t8.CTX, f"job-m{i}", "byoc_kubernetes", "TERMINATING", byoc),
            )
        session.commit()
        check(
            "H7",
            "the record listing is bounded at the cap plus one",
            len(asyncio.run(store.list_open("byoc_kubernetes"))) == rcs.MAX_LISTED_RECORDS + 1,
        )
        check(
            "H8",
            "the binding module is the one the CLI builds",
            rcb.SqlReconciliationStore is type(store),
        )


# --- J: pre-review round 2 pins ---------------------------------------------------------------------


def hidden_listing(w: World, lease):
    """A provider whose sweep listing misses `lease`'s Job (it appears right after the listing)."""
    p = t4.provider(w.k)
    original = p.sweep_inventory_now

    def listing():
        saved = w.k.jobs.pop(lease.job_name)
        try:
            return original()
        finally:
            w.k.jobs[lease.job_name] = saved

    p.sweep_inventory_now = listing
    return p


def exact_result_dict(result) -> bool:
    return set(result.to_dict()) == {
        "status",
        "code",
        "provider",
        "counts",
        "findings",
        "alerts",
        "alerts_undelivered",
        "terminations",
        "absent_leases",
    }


def section_j(sweeper=None) -> list[bool]:
    """Returns the pass/fail of each pin (section F's fault injection reruns the first)."""
    mod = sweeper or sw
    outcomes: list[bool] = []

    def pin(tag, text, ok):
        outcomes.append(bool(ok))
        if sweeper is None:
            check(tag, text, ok)

    # J1: an old, twice-absent lease whose Job appears between the listing and the terminate.
    w = world()
    mine = job(w)
    result = sweep(
        w, provider=hidden_listing(w, mine), absent=frozenset({mine.lease_id}), sweeper=mod
    )
    pin(
        "J1",
        "the no-delete guard: a Job that appears after the listing is never deleted on the stale-"
        "lease path; its lease stays active; the run reports it unresolved",
        mine.job_name in w.k.jobs
        and not deletes(w)
        and w.leases.rows[mine.lease_record_id].state == "active"
        and [(f.classification, f.code) for f in result.findings]
        == [("orphan_unresolved", "termination_refused")],
    )
    if sweeper is not None:
        return outcomes
    # J2: an org-A lease whose namespace is now bound to org B: unknown for A (alerted).
    w = cluster_world()
    w.k.extra_namespaces = [namespace("ns2", org=t4.OTHER_ORG, project=t4.PROJ)]
    ns2 = vt.scope_digest("byoc_kubernetes", "ks-uid", "ns2")
    mine = job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest=ns2
    )
    other_leases = with_list_active(t4.JobLeases())
    result = clusters(w, leases_for=lambda org: w.leases if org == t4.ORG else other_leases)
    check(
        "J2",
        "a lease whose scope is now visited only by ANOTHER organization's pass is "
        "lease_scope_unknown for its own organization (alerted, never cleared)",
        result.unknown_scope_leases == (mine.lease_id,)
        and w.leases.rows[mine.lease_record_id].state == "active",
    )
    # J3: a young lease without its Job and an open record for it: the grace period holds.
    w = world()
    mine = job(w)
    w.leases.acquired[mine.lease_record_id] = NOW - timedelta(seconds=5)
    gone(w, mine)
    key = f"{t4.ORG}/{mine.lease_id}/{mine.lease_id}"
    w.store.rows[key] = vt.ReconciliationRecord(
        key,
        t4.ORG,
        t4.PROJ,
        mine.lease_id,
        mine.lease_id,
        "byoc_kubernetes",
        "RECONCILIATION_REQUIRED",
        3,
        "attempts_exhausted",
        True,
        "r",
    )
    result = sweep(w, absent=frozenset({mine.lease_id}))
    check(
        "J3",
        "an open record never bypasses the grace period: a 5 s old lease with no Job is reported, "
        "not re-driven, not released",
        classes(result) == ["lease_without_resource"]
        and w.leases.rows[mine.lease_record_id].state == "active"
        and w.store.rows[key].state == "RECONCILIATION_REQUIRED",
    )
    # J4: the result shapes are exact (they are the run's evidence).
    w = world()
    mine = job(w)
    result = sweep(w)
    check(
        "J4",
        "SweepFinding and SweepResult serialise exactly",
        result.findings[0].to_dict()
        == {"lease_id": mine.lease_id, "classification": "in_use", "code": ""}
        and exact_result_dict(result)
        and result.to_dict()["findings"] == [result.findings[0].to_dict()]
        and result.to_dict()["absent_leases"] == []
        and result.to_dict()["alerts_undelivered"] == 0
        and result.to_dict()["code"] == "swept",
    )
    # J5: a BLOCKED pass keeps what it already did and raised.
    w = world()
    mine = job(w)
    release(w, mine)

    def broken_list():
        raise RuntimeError("db down")

    w.leases.list_active = broken_list
    result = sweep(w)
    check(
        "J5",
        "a pass BLOCKED after a termination keeps that termination, its findings and its alert",
        result.status == "BLOCKED"
        and len(result.terminations) == 1
        and result.to_dict()["terminations"][0]["status"] == "CLEARED"
        and classes(result) == ["orphan_cleared"]
        and result.alerts == ("lease_store_unavailable",)
        and exact_result_dict(result),
    )
    # J6: an undeliverable alert on a SWEPT pass is counted.
    w = world()
    mine = job(w)
    del w.leases.rows[mine.lease_record_id]
    result = sweep(w, alerts=Alerts(fail=True))
    check(
        "J6",
        "a SWEPT pass whose alert cannot be delivered counts it (alerts_undelivered 1)",
        result.status == "SWEPT"
        and result.alerts_undelivered == 1
        and result.to_dict()["alerts_undelivered"] == 1,
    )
    # J7: RECONCILIATION_REQUIRED raises FTF-0808's alert only, no extra sweeper alert.
    w = world()
    mine = job(w)
    release(w, mine)
    w.k.delete_keeps = True
    result = sweep(w)
    check(
        "J7",
        "an unresolved orphan raises FTF-0808's alert and no extra sweeper alert",
        classes(result) == ["orphan_unresolved"]
        and not w.alerts.raised
        and len(w.termination_alerts.raised) == 1,
    )
    # J8: malformed lease rows are BLOCKED, never a crash.
    for what in ("get", "find"):
        w = world()
        mine = job(w)
        setattr(w.leases, what, lambda *_a: object())
        result = sweep(w)
        check(
            "J8",
            f"a malformed row from the lease store's {what}: BLOCKED lease_store_unavailable",
            (result.status, result.code) == ("BLOCKED", "lease_store_unavailable"),
        )
    # J9: the open-record list: not a list, and the exact bound.
    w = world()

    async def not_a_list(provider):
        return "x"

    w.store.list_open = not_a_list
    result = sweep(w)
    check(
        "J9",
        "an open-record listing that is not a list: BLOCKED reconciliation_store_unavailable",
        (result.status, result.code) == ("BLOCKED", "reconciliation_store_unavailable"),
    )
    for size, blocked in ((sw.MAX_OPEN_RECORDS, False), (sw.MAX_OPEN_RECORDS + 1, True)):
        w = world()
        foreign = vt.ReconciliationRecord(
            "k",
            t4.ORG,
            t4.OTHER_PROJ,
            "j",
            "l",
            "byoc_kubernetes",
            "TERMINATING",
            0,
            "intent",
            True,
            "r",
        )

        async def many(provider, size=size, foreign=foreign):
            return [foreign] * size

        w.store.list_open = many
        result = sweep(w)
        check(
            "J9b",
            f"{size} open records: {'BLOCKED' if blocked else 'read'}",
            (result.status == "BLOCKED") is blocked,
        )
    w = world()
    w.leases.list_active = (
        lambda: [
            types.SimpleNamespace(
                lease_record_id="r",
                resource_id="x",
                state="active",
                scope_digest="1" * 64,
                acquired_at=OLD,
            )
        ]
        * sw.MAX_ACTIVE_LEASES
    )
    result = sweep(w)
    check("J10", "exactly MAX_ACTIVE_LEASES active leases are read", result.status == "SWEPT")
    # J11: the cluster result shape, a cluster alert that cannot be delivered.
    w = cluster_world()
    w.k.extra_namespaces = [namespace("half", org=t4.ORG)]
    result = clusters(w, alerts=Alerts(fail=True))
    check(
        "J11",
        "the cluster result serialises exactly and counts an undelivered cluster alert",
        set(result.to_dict())
        == {
            "status",
            "provider",
            "scopes",
            "blocked_clusters",
            "alerts",
            "alerts_undelivered",
            "unknown_scope_leases",
            "unbound_org_scopes",
        }
        and set(result.to_dict()["scopes"][0])
        >= {"cluster", "organization_id", "project_id", "scope_digest", "counts"}
        and result.to_dict()["scopes"][0]["cluster"] == 0
        and result.alerts_undelivered == 1
        and result.to_dict()["alerts_undelivered"] == 1,
    )
    # J12: the per-organization unknown-scope listing: not a list, the exact bound.
    w = cluster_world()
    w.leases.list_active = lambda: "x"
    real = with_list_active(t4.JobLeases())
    result = clusters(w, leases_for=lambda org: w.leases)
    check(
        "J12",
        "an active-lease listing that is not a list at the cluster level alerts "
        "lease_store_unavailable",
        result.alerts.count("lease_store_unavailable") >= 1,
    )
    w = cluster_world()
    rows = [
        types.SimpleNamespace(
            lease_record_id="r",
            resource_id="x",
            state="active",
            scope_digest=LIVE,
            acquired_at=OLD,
        )
    ] * sw.MAX_ACTIVE_LEASES
    w.leases.list_active = lambda: rows
    result = clusters(w)
    check(
        "J12b",
        "exactly MAX_ACTIVE_LEASES at the cluster level: read, none unknown, no alert",
        not result.unknown_scope_leases and "lease_store_unavailable" not in result.alerts,
    )
    del real
    # J13: a failed read that still printed JSON is a failure; the exact job bound.
    k = ClusterK8s()
    k.fail["kube-system"] = t4.R(1, json.dumps({"metadata": {"uid": "x"}}), "boom")
    check(
        "J13",
        "a nonzero kubectl exit with valid JSON on stdout is cluster_unreachable",
        getattr(bk.discover_sweep_scopes(k), "code", None) == "cluster_unreachable",
    )
    w = world()
    template = job_named(w, job(w))
    for i in range(bk.MAX_SWEEP_JOBS - 1):
        copy = json.loads(json.dumps(template))
        copy["metadata"]["name"] = f"copy-{i}"
        w.k.jobs[f"copy-{i}"] = copy
    inventory = t4.provider(w.k).sweep_inventory_now()
    check(
        "J13b",
        "exactly MAX_SWEEP_JOBS Jobs are read by one pass",
        isinstance(inventory, bk.SweepInventory) and len(inventory.jobs) == bk.MAX_SWEEP_JOBS,
    )
    # J14: the CLI's per-scope provider writes its own content-free span/log events.
    saved = {n: getattr(worker, n) for n in CLI_SAVED}
    try:
        w = cluster_world()
        mine = job(w)
        release(w, mine)
        rc, lines, events, *_ = run_sweep_cli(w.k)
        check(
            "J14",
            "the sweep's provider emits its span and log events (the terminate is observed)",
            rc == 0
            and any(
                e.get("event") == "span" and e.get("name") == "byoc_kubernetes_terminate"
                for e in events
            ),
        )
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)
    return outcomes


# --- K: mutation-gate pins (exact bounds, container types, malformed inputs) ------------------------


def section_k() -> None:
    valid = types.SimpleNamespace(
        lease_record_id="r", resource_id="x", state="active", scope_digest="1" * 64, acquired_at=OLD
    )
    for value, why in (((valid,), "a tuple"), ([object()], "a list holding a malformed row")):
        w = world()
        w.leases.list_active = lambda value=value: value
        result = sweep(w)
        check(
            "K1",
            f"active leases given as {why}: BLOCKED lease_store_unavailable",
            (result.status, result.code) == ("BLOCKED", "lease_store_unavailable"),
        )
    w = world()
    w.leases.list_active = lambda: [valid] * (sw.MAX_ACTIVE_LEASES + 1)
    check("K2", "one active lease over the bound: BLOCKED", sweep(w).status == "BLOCKED")
    w = world()

    async def malformed_records(provider):
        return [object()]

    w.store.list_open = malformed_records
    result = sweep(w)
    check(
        "K3",
        "a malformed open record: BLOCKED reconciliation_store_unavailable",
        (result.status, result.code) == ("BLOCKED", "reconciliation_store_unavailable"),
    )
    w = cluster_world()
    w.leases.list_active = lambda: (valid,)
    result = clusters(w)
    check(
        "K4",
        "at the cluster level, active leases given as a tuple alert lease_store_unavailable",
        "lease_store_unavailable" in result.alerts,
    )

    class Fixed:
        organizations = frozenset((t4.ORG,))

        def __init__(self, found) -> None:
            self.found = found

        def discover(self):
            return self.found

        def provider_for(self, binding, leases):
            raise AssertionError("no scope may be visited")

    good = {
        "kube_system_uid": "ks-uid",
        "bindings": (),
        "invalid_namespaces": 0,
        "unbound_job_namespaces": 0,
        "conflicting_jobs": 0,
    }
    for change, why in (
        ({"kube_system_uid": ""}, "an empty kube-system uid"),
        ({"kube_system_uid": 5}, "a non-string uid"),
        ({"bindings": []}, "bindings that are not a tuple"),
        ({"invalid_namespaces": -1}, "a negative count"),
        ({"conflicting_jobs": True}, "a boolean count"),
        ({"unbound_job_namespaces": "1"}, "a string count"),
    ):
        w = cluster_world()
        result = clusters(w, Fixed(types.SimpleNamespace(**{**good, **change})))
        check(
            "K5",
            f"a discovery with {why} is BLOCKED (inventory_unreadable), no scope visited",
            result.blocked_clusters == 1 and result.alerts == ("inventory_unreadable",),
        )
    w = cluster_world()
    result = clusters(w, Fixed(types.SimpleNamespace(**good)))
    check("K5b", "a well-formed empty discovery is read", result.blocked_clusters == 0)
    # One lease store per organization even with several of its namespaces.
    w = cluster_world()
    w.k.extra_namespaces = [namespace("second", org=t4.ORG, project=t4.OTHER_PROJ)]
    asked = []
    result = clusters(w, leases_for=lambda org: asked.append(org) or w.leases)
    check(
        "K6",
        "two namespaces of one organization: two scopes, ONE lease store",
        len(result.scopes) == 2 and asked == [t4.ORG],
    )
    # The cluster-wide Job bound, exactly.
    for size, blocked in (
        (bk.MAX_SWEEP_CLUSTER_JOBS, False),
        (bk.MAX_SWEEP_CLUSTER_JOBS + 1, True),
    ):
        k = ClusterK8s()
        stub = {
            "metadata": {
                "name": "j",
                "namespace": t4.NS,
                "labels": {bk.ORGANIZATION_LABEL: t4.ORG, bk.PROJECT_LABEL: t4.PROJ},
            }
        }
        k.fail["all-jobs"] = t4.R(0, json.dumps({"items": [stub] * size}), "")
        got = bk.discover_sweep_scopes(k)
        check(
            "K7",
            f"{size} Factory Jobs cluster-wide: {'BLOCKED' if blocked else 'read'}",
            (getattr(got, "code", None) == "job_state_unknown") is blocked,
        )


# --- L: the byoc-kubernetes entry this PR reshaped (the sweep branches off before the provider) ---


def section_l() -> None:
    parser = worker._parser()
    lease = str(uuid.uuid4())
    logs = parser.parse_args(
        ["byoc-kubernetes", "logs", *t4.scope(), "--lease-id", lease, "--limit-bytes", "10"]
    )
    try:
        with redirect_stderr(io.StringIO()):
            parser.parse_args(
                [
                    "byoc-kubernetes",
                    "status",
                    *t4.scope(),
                    "--lease-id",
                    lease,
                    "--limit-bytes",
                    "10",
                ]
            )
        status_refused = False
    except SystemExit:
        status_refused = True
    check(
        "L1",
        "only `logs` takes --limit-bytes (status refuses it); `sweep` takes no tenant scope flags",
        logs.limit_bytes == 10 and status_refused,
    )
    saved = {n: getattr(worker, n) for n in CLI_SAVED}
    try:
        job = str(uuid.uuid4())
        for command, extra, leases_built, key_resolved, exit_code in (
            # an unknown job: a typed refusal from the provider -> exit 3
            ("status", ["--lease-id", lease], False, True, 3),
            ("cancel", ["--lease-id", lease], True, True, 3),
            ("validate", t4.policy_args(), False, False, 0),
            # no database: the verified termination's own REFUSED result -> exit 3
            # (FTF-0802-F1: a verified termination names the fencing epoch it holds)
            (
                "terminate-verified",
                ["--job-id", job, "--lease-id", lease, "--fencing-epoch", "1"],
                True,
                True,
                3,
            ),
        ):
            built, resolved = [], []
            k = t4.FakeK8s()
            worker.KUBECTL_FACTORY = lambda context, k=k: k
            worker.BYOC_CONTROLS = t4.Controls()
            worker.BYOC_JOB_LEASES = lambda environ, org, k=k, b=built: b.append(
                org
            ) or t4.leases_of(k)
            worker.BYOC_IDENTITY_KEY = lambda environ, r=resolved: r.append(1) or t4.IDENTITY_KEY
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = worker.main(["byoc-kubernetes", command, *t4.scope(), *extra], env={})
            check(
                "L2",
                f"`byoc-kubernetes {command}` still reaches the provider (exit {rc} == {exit_code}): "
                f"job leases "
                f"{'built' if leases_built else 'not built'}, identity key "
                f"{'resolved' if key_resolved else 'not resolved'}",
                rc == exit_code
                and out.getvalue().startswith("{")
                and bool(built) is leases_built
                and bool(resolved) is key_resolved,
            )
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)


# --- M: FTF-0809-P2, local device leases that never beat (migration 0057) -------------------------


def _alembic_sql(action: str, revisions: str) -> list[str]:
    import os
    import subprocess

    done = subprocess.run(
        [sys.executable, "-m", "alembic", action, revisions, "--sql"],
        cwd=str(ROOT / "apps" / "api"),
        capture_output=True,
        text=True,
        env={**os.environ, "SOVRA_DATABASE_URL": "postgresql+psycopg://x:y@localhost:5432/z"},
    )
    assert done.returncode == 0, done.stderr[-500:]
    blocks = [" ".join(b.split()) for b in done.stdout.split("\n\n")]
    return [b for b in blocks if b and not b.startswith("--") and b not in ("BEGIN;", "COMMIT;")]


def _migration(name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "apps" / "api" / "alembic" / "versions" / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class LocalPort:
    """FTF-0808's provider port over one local lease: terminate releases it (like the real
    LocalNvidiaProvider), the inventory reads its holder and state."""

    def __init__(self, holders: dict, fail=None) -> None:
        self.holders = holders  # lease_id -> [holder, state]
        self.fail = fail
        self.terminated: list[str] = []
        self.bound_to: list[tuple] = []

    def bound(self, request):
        # FTF-0802-F1: terminate_and_verify binds the port to the request's holder and epoch.
        self.bound_to.append((request.lease_id, request.holder_ref, request.fencing_epoch))
        return self

    async def terminate(self, lease_id):
        self.terminated.append(lease_id)
        if self.fail == "keep":
            return vt.TerminationOutcome(kind=vt.OutcomeKind.BLOCKED, code="termination_unverified")
        self.holders[lease_id][1] = "released"
        return vt.TerminationOutcome(kind=vt.OutcomeKind.TERMINATED, verified=True)

    async def inventory(self, lease_id):
        holder, state = self.holders[lease_id]
        kind = vt.InventoryKind.ABSENT if state == "released" else vt.InventoryKind.PRESENT
        return vt.Inventory(kind=kind, holder_ref=holder)


def claim_epoch(lease_id: str) -> int:
    """A claimed lease's fencing epoch in the doubles: fixed per lease id, never 0."""
    return 1 + int(uuid.UUID(lease_id)) % 1000


class Claims:
    """The P2 claim store double: never-beaten leases, the claim (first commit wins), the claimed."""

    def __init__(self, unbeaten=(), lost=None, holders=None) -> None:
        self.unbeaten_ids = list(unbeaten)
        self.lost = dict(lost or {})  # lease_id -> refusal code
        self.holders = holders if holders is not None else {}
        self.claimed: list[str] = []
        self.fail: str | None = None

    def unbeaten(self, provider):
        if self.fail == "unbeaten":
            raise RuntimeError("db down")
        assert provider == "local_nvidia"
        return [x for x in self.unbeaten_ids if x not in self.claimed]

    def claim_unbeaten(self, lease_id, provider):
        key = str(lease_id)
        if key in self.lost:
            import workers.training.worker_heartbeat as wh

            raise wh.HeartbeatRefused(self.lost[key])
        self.claimed.append(key)
        return types.SimpleNamespace(
            lease_id=key, holder_ref=self.holders[key][0], fencing_epoch=claim_epoch(key)
        )

    def claimed_unbeaten(self, provider):
        if self.fail == "claimed":
            raise RuntimeError("db down")
        return [
            types.SimpleNamespace(
                lease_id=x, holder_ref=self.holders[x][0], fencing_epoch=claim_epoch(x)
            )
            for x in self.claimed
            if self.holders[x][1] == "active"
        ]


def local(orgs, claims=None, port=None, store=None, alerts=None, **kw):
    w = world()
    holders = {}
    claims = claims if claims is not None else Claims(holders=holders)
    port = port if port is not None else LocalPort(claims.holders)
    store = store if store is not None else w.store
    result = asyncio.run(
        sw.sweep_local(
            tuple(orgs),
            request_id="sweep-local-1",
            claims_for=kw.get("claims_for", lambda org: claims),
            port_for=kw.get("port_for", lambda org: port),
            store_for=kw.get("store_for", lambda org: store),
            alerts=alerts or w.alerts,
            termination_alerts=w.termination_alerts,
            sleep=_no_sleep,
            max_attempts=kw.get("max_attempts", vt.DEFAULT_MAX_ATTEMPTS),
        )
    )
    return result, w, claims, port, store


def section_m() -> None:
    import workers.training.unbeaten_claim_binding as ucb  # noqa: F401 -- the module the CLI builds

    m56, m57 = _migration("0056_compute_lease_heartbeats"), _migration("0057_unbeaten_lease_claims")
    up = _alembic_sql("upgrade", "0056_compute_lease_heartbeats:0057_unbeaten_lease_claims")
    down = _alembic_sql("downgrade", "0057_unbeaten_lease_claims:0056_compute_lease_heartbeats")
    expected_up = [
        *(
            f"ALTER TABLE compute_lease_heartbeats ALTER COLUMN {c} DROP NOT NULL;"
            for c in m57.BEAT_COLUMNS
        ),
        f"ALTER TABLE compute_lease_heartbeats ADD CONSTRAINT {m57.KIND} CHECK ({m57.KIND_SQL});",
        " ".join(m57.GUARD_0057.split()) + ";",
    ]
    check(
        "M1",
        "0056 -> 0057 renders exactly: eight DROP NOT NULL, the kind CHECK, the new guard "
        "(the chain is pinned by name, never the current head)",
        up[:-1] == expected_up
        and up[-1].startswith(
            "UPDATE alembic_version SET version_num='0057_unbeaten_lease_claims'"
        ),
    )
    expected_down = [
        "ALTER TABLE compute_lease_heartbeats NO FORCE ROW LEVEL SECURITY;",
        " ".join(m57._REFUSE_DOWNGRADE.split()) + ";",
        "ALTER TABLE compute_lease_heartbeats FORCE ROW LEVEL SECURITY;",
        " ".join(m57.GUARD_0056.split()) + ";",
        f"ALTER TABLE compute_lease_heartbeats DROP CONSTRAINT {m57.KIND};",
        *(
            f"ALTER TABLE compute_lease_heartbeats ALTER COLUMN {c} SET NOT NULL;"
            for c in m57.BEAT_COLUMNS
        ),
    ]
    check(
        "M2",
        "0057 -> 0056 renders exactly: refused while a claim row exists, then 0056's function, "
        "the CHECK dropped, the NOT NULLs back; FORCE restored",
        down[:-1] == expected_down,
    )
    check(
        "M3",
        "the downgrade's function is 0056's byte for byte (only CREATE -> CREATE OR REPLACE)",
        m57.GUARD_0056 == m56.GUARD_SQL.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1),
    )
    body = m57.GUARD_0057
    check(
        "M4",
        "the new guard: a claim INSERT only past the first-beat window, with no beat (job_id "
        "NULL) and a request id; identity checks are IS DISTINCT FROM; no GRANT or policy here",
        "IF NEW.reaped_at IS NOT NULL THEN IF NEW.reap_request_id IS NULL OR NEW.job_id IS NOT NULL"
        in body
        and "IF now() < l.acquired_at + make_interval(secs => NEW.expiry_seconds) THEN "
        "RAISE EXCEPTION 'lease_heartbeat_not_expired'"
        in body
        and " <> OLD." not in body
        and not any(("GRANT" in x or "POLICY" in x or "ROW LEVEL" in x) for x in up),
    )
    check(
        "M5",
        "the kind CHECK: all eight beat columns set, or all NULL with reaped_at set",
        m57.KIND_SQL
        == "("
        + " AND ".join(f"{c} IS NOT NULL" for c in m57.BEAT_COLUMNS)
        + ") OR ("
        + " AND ".join(f"{c} IS NULL" for c in m57.BEAT_COLUMNS)
        + " AND reaped_at IS NOT NULL)",
    )

    org = t4.ORG
    a, b, c = (str(uuid.uuid4()) for _ in range(3))
    claims = Claims(
        unbeaten=[a, b, c],
        lost={b: "lease_has_heartbeat", c: "not_expired"},
        holders={a: ["holder-a", "active"], b: ["holder-b", "active"], c: ["holder-c", "active"]},
    )
    result, w, claims, port, store = local([org], claims=claims)
    org_result = result.organizations[0][1]
    check(
        "M6",
        "a never-beaten lease is claimed, then terminated through FTF-0808 (record CLEARED, "
        "project 'unbound'; FTF-0802-F1: bound to the claimed holder and fencing epoch); a lost "
        "claim (a beat won, inside the window) is left alone",
        [(f.lease_id, f.classification, f.code) for f in org_result.findings]
        == [
            (b, "claim_lost", "lease_has_heartbeat"),
            (c, "claim_lost", "not_expired"),
            (a, "unbeaten_cleared", "cleared"),
        ]
        and port.terminated == [a]
        and port.bound_to == [(a, "holder-a", claim_epoch(a))]
        and store.rows[f"{org}/{a}/{a}"].state == "CLEARED"
        and store.rows[f"{org}/{a}/{a}"].project_id == "unbound"
        and not result.needs_attention
        and org_result.provider == "local_nvidia",
    )
    check(
        "M7",
        "only a CLAIMED lease is ever terminated (the lost ones are never touched)",
        set(port.terminated) == {a} and claims.holders[b][1] == "active",
    )
    # A claim taken by an earlier pass whose termination did not finish is re-driven.
    claims = Claims(unbeaten=[a], holders={a: ["holder-a", "active"]})
    port = LocalPort(claims.holders, fail="keep")
    first, w, claims, port, store = local([org], claims=claims, port=port, max_attempts=1)
    open_records = [r for r in store.rows.values() if r.lease_id == a]
    check(
        "M8a",
        "FTF-0802-F1 branch (a local terminate that cannot verify the holder gone): the lease stays "
        "active and claimed, its record RECONCILIATION_REQUIRED with the charge open",
        claims.holders[a][1] == "active"
        and claims.claimed == [a]
        and [(r.state, r.pending_charges_open) for r in open_records]
        == [("RECONCILIATION_REQUIRED", True)],
    )
    port.fail = None
    again = asyncio.run(
        sw.sweep_local(
            (org,),
            request_id="sweep-local-2",
            claims_for=lambda o: claims,
            port_for=lambda o: port,
            store_for=lambda o: store,
            alerts=w.alerts,
            termination_alerts=w.termination_alerts,
            sleep=_no_sleep,
        )
    )
    check(
        "M8",
        "a claimed lease that could not be shown gone is RECONCILIATION_REQUIRED (FTF-0808 alert) "
        "and the next pass re-drives the claim to CLEARED",
        [f.classification for f in first.organizations[0][1].findings] == ["orphan_unresolved"]
        and len(w.termination_alerts.raised) == 1
        and first.needs_attention
        and [f.classification for f in again.organizations[0][1].findings] == ["unbeaten_cleared"],
    )
    # The holder changed under the claim: FTF-0808 refuses (cleanup_owner_mismatch) and alerts.
    claims = Claims(unbeaten=[a], holders={a: ["holder-a", "active"]})
    port = LocalPort({a: ["someone-else", "active"]})
    result, w, *_ = local([org], claims=claims, port=port)
    check(
        "M9",
        "a claimed lease whose holder no longer matches is refused, alerted, never released",
        [f.code for f in result.organizations[0][1].findings] == ["cleanup_owner_mismatch"]
        and "orphan_termination_refused" in result.organizations[0][1].alerts
        and port.holders[a][1] == "active",
    )
    result, w, *_ = local([])
    check(
        "M10",
        "no organization configured: BLOCKED with one organizations_not_configured alert",
        result.to_dict()["status"] == "BLOCKED"
        and result.alerts == ("organizations_not_configured",)
        and w.alerts.raised[0].provider == "local_nvidia"
        and w.alerts.raised[0].organization_id is None,
    )
    for kw, code, why in (
        ({"claims_for": lambda o: None}, "lease_store_unavailable", "no claim store"),
        ({"port_for": lambda o: None}, "lease_store_unavailable", "no local provider"),
        ({"store_for": lambda o: None}, "reconciliation_store_unavailable", "no record store"),
        (
            {"claims_for": lambda o: 1 / 0},
            "lease_store_unavailable",
            "a store that cannot be built",
        ),
    ):
        result, w, *_ = local([org], **kw)
        r = result.organizations[0][1]
        check(
            "M11",
            f"{why}: the organization's pass is BLOCKED {code} with its alert",
            (r.status, r.code) == ("BLOCKED", code)
            and r.alerts == (code,)
            and w.alerts.raised[0].organization_id == org,
        )
    for fail, why in (("unbeaten", "the unbeaten list"), ("claimed", "the claimed list")):
        claims = Claims(unbeaten=[a], holders={a: ["holder-a", "active"]})
        claims.fail = fail
        result, *_ = local([org], claims=claims)
        check(
            "M12",
            f"{why} unreadable: BLOCKED lease_store_unavailable",
            result.organizations[0][1].code == "lease_store_unavailable",
        )
    claims = Claims(unbeaten=[a], lost={a: "stale_epoch"}, holders={a: ["holder-a", "active"]})
    result, *_ = local([org], claims=claims)
    check(
        "M13",
        "a claim refusal that is not a lost race (stale_epoch) blocks the pass, nothing terminated",
        result.organizations[0][1].code == "lease_store_unavailable",
    )
    for value, why in (
        ("x", "not a list"),
        ([str(uuid.uuid4())] * (sw.MAX_ACTIVE_LEASES + 1), "oversized"),
    ):
        claims = Claims()
        claims.unbeaten = lambda provider, value=value: value
        result, *_ = local([org], claims=claims)
        check(
            "M14",
            f"an unbeaten list {why}: BLOCKED",
            result.organizations[0][1].status == "BLOCKED",
        )
    claims = Claims()
    claims.claimed_unbeaten = lambda provider: [types.SimpleNamespace(lease_id=5, holder_ref="h")]
    result, *_ = local([org], claims=claims)
    check("M15", "a malformed claimed row: BLOCKED", result.organizations[0][1].status == "BLOCKED")
    claims = Claims()
    claims.claimed_unbeaten = lambda provider: "x"
    result, *_ = local([org], claims=claims)
    check(
        "M15b",
        "a claimed list that is not a list: BLOCKED",
        result.organizations[0][1].status == "BLOCKED",
    )
    org_b = t4.OTHER_ORG
    seen = []
    result, *_ = local([org, org_b], claims_for=lambda o: seen.append(o) or Claims())
    check(
        "M16",
        "each configured organization gets its own pass and its own stores, in order",
        seen == [org, org_b]
        and [o for o, _r in result.organizations] == [org, org_b]
        and set(result.to_dict())
        == {
            "status",
            "provider",
            "organizations",
            "alerts",
            "alerts_undelivered",
            "gpu_processes",
            # FTF-0809-P3-F1: the pass's health (SWEPT/ATTENTION/BLOCKED) and needs_attention.
            "health",
            "needs_attention",
        }
        and result.to_dict()["gpu_processes"] == {"check": "not_run", "unattributed_devices": 0}
        and result.to_dict()["organizations"][1]["organization_id"] == org_b,
    )
    result, *_ = local([], alerts=Alerts(fail=True))
    check("M17", "an undeliverable alert is counted", result.alerts_undelivered == 1)

    # The "unbound" marker (Control-plane conditions): one constant, never a real project.
    sys.path.insert(0, str(ROOT / "apps" / "api"))
    from sqlalchemy.dialects.postgresql import UUID as PgUUID

    from app.projects.project_schema import Project

    try:
        uuid.UUID(sw.UNBOUND_PROJECT)
        parses = True
    except ValueError:
        parses = False
    try:
        bk.BYOCKubernetesProvider(
            kubectl=t4.FakeK8s(),
            organization_id=t4.ORG,
            project_id=sw.UNBOUND_PROJECT,
            namespace=t4.NS,
        )
        provider_accepts = True
    except ValueError:
        provider_accepts = False
    try:
        worker._canonical_uuid(sw.UNBOUND_PROJECT)
        cli_accepts = True
    except ValueError:
        cli_accepts = False
    check(
        "M23",
        "the 'unbound' marker can never be a project: project ids are UUIDs (projects.id is a "
        "UUID column) and the marker is refused where a project is bound (the BYOC provider, the "
        "worker CLI's canonical-UUID check)",
        not parses
        and isinstance(Project.__table__.c.id.type, PgUUID)
        and not provider_accepts
        and not cli_accepts
        and sw.UNBOUND_PROJECT == "unbound",
    )
    # FTF-0808's local reconcile reads a record's project as given ("no project" is carried, not
    # matched against a project): a stored "unbound" record re-drives to CLEARED.
    key = f"{org}/{a}/{a}"
    store = MemStore()
    store.rows[key] = vt.ReconciliationRecord(
        key,
        org,
        sw.UNBOUND_PROJECT,
        a,
        a,
        "local_nvidia",
        "RECONCILIATION_REQUIRED",
        1,
        "attempts_exhausted",
        True,
        "r",
    )
    saved_sleep = worker.VERIFIED_SLEEP
    worker.VERIFIED_SLEEP = _no_sleep
    try:
        reconcile_port = LocalPort({a: ["holder-a", "active"]})
        result = worker._verified_run(
            reconcile_port,
            store,
            None,
            reconcile_key=key,
            reconcile_as=("local_nvidia", None, "holder-a"),
            reconcile_epoch=claim_epoch(a),
        )
    finally:
        worker.VERIFIED_SLEEP = saved_sleep
    check(
        "M24",
        "`device-lease reconcile` of an 'unbound' record: CLEARED, the marker carried unchanged "
        "(FTF-0802-F1: the port bound to the holder and the epoch the command names)",
        result.status == "CLEARED"
        and store.rows[key].project_id == sw.UNBOUND_PROJECT
        and reconcile_port.bound_to == [(a, "holder-a", claim_epoch(a))],
    )

    # The live caller.
    saved = {n: getattr(worker, n) for n in (*CLI_SAVED, "UNBEATEN_CLAIMS", "LEASE_STORE")}
    try:
        holders = {a: ["holder-a", "active"]}
        claims = Claims(unbeaten=[a], holders=holders)
        stores = []

        class LeaseStoreDouble:
            def __init__(self, org):
                stores.append(org)

        worker.UNBEATEN_CLAIMS = lambda environ, o: claims
        worker.LEASE_STORE = lambda environ, o: LeaseStoreDouble(o)
        record = MemStore()
        worker.RECONCILIATION_STORE = lambda environ, o, scope: stores.append(scope) or record
        worker.VERIFIED_SLEEP = _no_sleep
        sleeps = []

        async def nap(seconds):
            sleeps.append(seconds)

        worker.SWEEP_SLEEP = nap
        real_adapt = vt.adapt_local_nvidia_provider
        vt.adapt_local_nvidia_provider = lambda provider: LocalPort(holders)
        try:

            def run(*argv, env=None):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = worker.main(["device-lease", "sweep", *argv], env=env or {})
                lines = [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{")]
                events = [json.loads(x) for x in err.getvalue().splitlines() if x.startswith("{")]
                return rc, lines, events

            rc, lines, events = run("--organization-id", org, "--passes", "2", "--every", "10")
            check(
                "M18",
                "CLI: two passes; the never-beaten lease cleared on the first; exit 0; the record "
                "store bound to the local scope; one summary line",
                rc == 0
                and len(lines) == 3
                and [f["classification"] for f in lines[0]["organizations"][0]["findings"]]
                == ["unbeaten_cleared"]
                and sleeps == [10.0]
                and sw.LOCAL_SCOPE in stores
                and lines[2]["status"] == "SWEEP_RUN"
                and lines[2]["passes"] == 2,
            )
            # Two organizations (pre-review round 1): every per-organization factory of the live
            # caller is built for THAT organization, and each sweeps only its own leases.
            other_org = t4.OTHER_ORG
            b = str(uuid.uuid4())
            both = {a: ["holder-a", "active"], b: ["holder-b", "active"]}
            per_org = {
                org: Claims(unbeaten=[a], holders=both),
                other_org: Claims(unbeaten=[b], holders=both),
            }
            built: dict[str, list[str]] = {"claims": [], "leases": [], "records": []}

            def claims_of(environ, o):
                built["claims"].append(str(o))
                return per_org[str(o)]

            def leases_of(environ, o):
                built["leases"].append(str(o))
                return LeaseStoreDouble(o)

            records_by_org = {org: MemStore(), other_org: MemStore()}

            def records_of(environ, o, scope):
                built["records"].append(str(o))
                return records_by_org[str(o)]

            worker.UNBEATEN_CLAIMS = claims_of
            worker.LEASE_STORE = leases_of
            worker.RECONCILIATION_STORE = records_of
            vt.adapt_local_nvidia_provider = lambda provider: LocalPort(both)
            rc, lines, events = run("--organization-id", other_org, "--organization-id", org)
            found = {
                o["organization_id"]: [(f["lease_id"], f["classification"]) for f in o["findings"]]
                for o in lines[0]["organizations"]
            }
            check(
                "M18b",
                "two organizations: the claim, lease and record stores are each built for their "
                "own organization, and each organization clears only its own never-beaten lease",
                rc == 0
                and sorted(built["claims"]) == sorted([org, other_org])
                and sorted(built["leases"]) == sorted([org, other_org])
                and sorted(built["records"]) == sorted([org, other_org])
                and found == {org: [(a, "unbeaten_cleared")], other_org: [(b, "unbeaten_cleared")]}
                and [r.lease_id for r in records_by_org[org].rows.values()] == [a]
                and [r.lease_id for r in records_by_org[other_org].rows.values()] == [b],
            )
            both[a][1] = "active"
            worker.UNBEATEN_CLAIMS = lambda environ, o: claims
            worker.LEASE_STORE = lambda environ, o: LeaseStoreDouble(o)
            worker.RECONCILIATION_STORE = lambda environ, o, scope: stores.append(scope) or record
            vt.adapt_local_nvidia_provider = lambda provider: LocalPort(holders)
            rc, lines, events = run(env={worker.SWEEP_ORGANIZATIONS_ENV: f" {org} , "})
            check(
                "M19",
                "SOVRA_SWEEP_ORGANIZATIONS configures the organizations",
                rc == 0 and lines[0]["organizations"][0]["organization_id"] == org,
            )
            rc, lines, events = run()
            check(
                "M20",
                "no organization configured: exit 3, BLOCKED, one organizations_not_configured alert",
                rc == 3
                and lines[0]["status"] == "BLOCKED"
                and [e.get("code") for e in events if e.get("event") == "sweeper_alert"]
                == ["organizations_not_configured"],
            )
            for argv, why in (
                (
                    ("--organization-id", org.upper().replace("1", "A")),
                    "a non-canonical organization",
                ),
                (("--organization-id", org, "--organization-id", org), "an organization twice"),
                (("--organization-id", org, "--every", "9.9"), "a cadence under 10 s"),
                (("--organization-id", org, "--passes", "0"), "zero passes"),
                (("--organization-id", org, "--max-attempts", "4"), "raising the attempts"),
            ):
                rc, lines, _ = run(*argv)
                check("M21", f"{why} is a usage error (exit 2)", rc == 2 and not lines)
            out = Path(tempfile.mkdtemp()) / "local.json"
            rc, lines, _ = run("--organization-id", org, "--evidence-out", str(out))
            check(
                "M22", "--evidence-out holds the summary", json.loads(out.read_text()) == lines[-1]
            )
        finally:
            vt.adapt_local_nvidia_provider = real_adapt
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)


# --- N: the claim store, its binding and the local sweep's edges (FTF-0809-P2) ----------------------


class _Rows:
    def __init__(self, value) -> None:
        self.value = value

    def scalars(self):
        return self

    def first(self):
        return self.value

    def all(self):
        return self.value

    def scalar_one(self):
        return self.value


class ClaimDB:
    """`execute_tenant_scoped` double: answers by statement, records the compiled SQL."""

    def __init__(self, lease=None, claimed=()) -> None:
        self.lease, self.claimed, self.calls = lease, list(claimed), []

    def __call__(self, session, org, statement):
        from sqlalchemy.dialects import postgresql

        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.calls.append((org, sql))
        if "JOIN compute_lease_heartbeats" in sql:
            return _Rows(self.claimed)
        return _Rows(self.lease)


class ClaimSession:
    NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    def __init__(self, error=None) -> None:
        self.added, self.expunged, self.error = [], [], error

    def execute(self, statement):
        return _Rows(self.NOW)

    @contextlib.contextmanager
    def begin_nested(self):
        yield

    def add(self, row):
        self.added.append(row)

    def flush(self):
        if self.error is not None:
            raise self.error

    def __contains__(self, row):
        return any(r is row for r in self.added)

    def expunge(self, row):
        self.expunged.append(row)
        self.added = [r for r in self.added if r is not row]


def _orig(message, constraint=None):
    class Orig(Exception):
        pass

    orig = Orig(message)
    orig.diag = types.SimpleNamespace(constraint_name=constraint)
    return orig


def section_n() -> None:
    sys.path.insert(0, str(ROOT / "apps" / "api"))
    import workers.training.unbeaten_claim_binding as ucb
    import workers.training.worker_heartbeat as wh
    from sqlalchemy.exc import DBAPIError, IntegrityError

    import app.compute.unbeaten_claim_store as ucs
    from app.compute.device_lease_store import DeviceLeaseActor
    from app.compute.lease_heartbeat_store import HeartbeatSettings

    org = uuid.UUID(t4.ORG)
    ctx = types.SimpleNamespace(organization_id=org)
    lease_id = uuid.uuid4()
    lease = types.SimpleNamespace(
        id=lease_id, provider="local_nvidia", holder_ref="holder-1", fencing_epoch=7
    )
    actor = DeviceLeaseActor("worker", "orphan-sweeper", "req-n")
    settings = HeartbeatSettings(interval_seconds=5, expiry_seconds=10)
    saved = (ucs.execute_tenant_scoped, ucs.write_audit_event)
    audits = []
    try:
        ucs.write_audit_event = lambda session, **kw: audits.append(kw)

        def claim(db, session=None, **over):
            ucs.execute_tenant_scoped = db
            args = {"provider": "local_nvidia", "settings": settings, "actor": actor, **over}
            target = over.pop("lease_id", lease_id) if "lease_id" in over else lease_id
            args.pop("lease_id", None)
            return ucs.claim_unbeaten(session or ClaimSession(), ctx, target, **args)

        def code(fn):
            try:
                fn()
            except ucs.UnbeatenClaimError as exc:
                return exc.code
            return None

        session = ClaimSession()
        db = ClaimDB(lease=lease)
        got = claim(db, session)
        row = session.added[0]
        check(
            "N1",
            "a claim adds ONE claim row: the lease's identity, the server settings, the request "
            "id, the database's time, and no beat column; one audit row; the claimed lease back",
            len(session.added) == 1
            and (row.lease_id, row.organization_id, row.provider, row.holder_ref, row.fencing_epoch)
            == (lease_id, org, "local_nvidia", "holder-1", 7)
            and (row.interval_seconds, row.expiry_seconds) == (5, 10)
            and (row.reap_request_id, row.reaped_at) == ("req-n", ClaimSession.NOW)
            and all(
                getattr(row, c) is None
                for c in (
                    "project_id",
                    "job_id",
                    "worker_id",
                    "seq",
                    "last_state",
                    "sent_at",
                    "valid_until",
                    "beat_sha256",
                )
            )
            and got == ucs.ClaimedLease(str(lease_id), "local_nvidia", "holder-1", 7)
            and got.to_dict()
            == {"lease_id": str(lease_id), "provider": "local_nvidia", "fencing_epoch": 7}
            and len(audits) == 1
            and audits[0]["action"] == "compute_lease_heartbeat.claim_unbeaten"
            and audits[0]["resource_id"] == str(lease_id)
            and audits[0]["details"] == {"provider": "local_nvidia", "fencing_epoch": 7}
            and audits[0]["organization_id"] == org,
        )
        check(
            "N2",
            "the lease is read in THIS organization by its id (row-level security + filter)",
            db.calls[0][0] == org
            and "compute_device_leases.organization_id = %(organization_id_1)s::UUID AND compute_device_leases.id = %(id_1)s::UUID"
            in db.calls[0][1],
        )
        for over, why in (
            ({"lease_id": str(lease_id)}, "a lease id that is not a UUID"),
            ({"provider": "aws"}, "an unknown provider"),
            (
                {"settings": types.SimpleNamespace(interval_seconds=5, expiry_seconds=10)},
                "settings of the wrong type",
            ),
            ({"actor": types.SimpleNamespace(request_id="r")}, "an actor of the wrong type"),
            ({"actor": DeviceLeaseActor("worker", "w", "bad id")}, "a request id with a space"),
        ):
            check(
                "N3",
                f"{why}: invalid_request, nothing read",
                code(lambda over=over: claim(ClaimDB(lease=lease), **over)) == "invalid_request",
            )
        check(
            "N4",
            "an unknown (or other tenant's) lease: lease_not_found",
            code(lambda: claim(ClaimDB(lease=None))) == "lease_not_found",
        )
        check(
            "N4b",
            "a lease of another provider: lease_not_found",
            code(
                lambda: claim(
                    ClaimDB(
                        lease=types.SimpleNamespace(
                            **{**vars(lease), "provider": "byoc_kubernetes"}
                        )
                    )
                )
            )
            == "lease_not_found",
        )
        for trigger, expected in (
            ("lease_heartbeat_not_expired", "not_expired"),
            ("lease_heartbeat_lease_not_active", "lease_not_active"),
            ("lease_heartbeat_stale_epoch", "stale_epoch"),
            ("lease_heartbeat_lease_not_found", "lease_not_found"),
        ):
            for kind in (IntegrityError, DBAPIError):
                session = ClaimSession(
                    error=kind("INSERT", {}, _orig(f"{trigger}\nCONTEXT: trigger"))
                )
                got = code(lambda session=session: claim(ClaimDB(lease=lease), session))
                check(
                    "N5",
                    f"the trigger's {trigger} ({kind.__name__}) is {expected}; the row is expunged",
                    got == expected and not session.added and len(session.expunged) == 1,
                )
        session = ClaimSession(
            error=IntegrityError(
                "INSERT", {}, _orig("duplicate key", "compute_lease_heartbeats_pkey")
            )
        )
        check(
            "N6",
            "the primary key (a first beat committed first): lease_has_heartbeat, row expunged",
            code(lambda: claim(ClaimDB(lease=lease), session)) == "lease_has_heartbeat"
            and len(session.expunged) == 1,
        )
        for error, why in (
            (
                IntegrityError(
                    "INSERT", {}, _orig("violates check", "ck_compute_lease_heartbeats_kind")
                ),
                "another constraint",
            ),
            (DBAPIError("INSERT", {}, _orig("connection lost")), "a database fault"),
            (
                IntegrityError("INSERT", {}, _orig("lease_heartbeat_reaped")),
                "an unmapped trigger code",
            ),
        ):
            session = ClaimSession(error=error)
            try:
                claim(ClaimDB(lease=lease), session)
                raised = None
            except Exception as exc:  # noqa: BLE001
                raised = exc
            check(
                "N7",
                f"{why} propagates as itself (never 'a beat won')",
                raised is error and len(session.expunged) == 1,
            )
        unknown = True
        for bad in ("made_up", "NOT_EXPIRED", " not_expired"):
            try:
                ucs.UnbeatenClaimError(bad)
                unknown = False
            except ValueError:
                pass
        check(
            "N8",
            "an unknown claim error code is refused",
            unknown and str(ucs.UnbeatenClaimError("not_expired")) == "not_expired",
        )

        claimed_lease = types.SimpleNamespace(
            id=lease_id, provider="local_nvidia", holder_ref="holder-1", fencing_epoch=7
        )
        db = ClaimDB(claimed=[claimed_lease])
        ucs.execute_tenant_scoped = db
        listed = ucs.claimed_unbeaten(ClaimSession(), ctx, provider="local_nvidia")
        check(
            "N9",
            "claimed_unbeaten: this organization's claim rows (no job) whose lease is active, oldest first",
            listed == [ucs.ClaimedLease(str(lease_id), "local_nvidia", "holder-1", 7)]
            and db.calls[0][1].endswith(
                "FROM compute_device_leases JOIN compute_lease_heartbeats ON compute_lease_heartbeats.lease_id = compute_device_leases.id "
                "\nWHERE compute_device_leases.provider = %(provider_1)s AND compute_device_leases.state = %(state_1)s "
                "AND compute_device_leases.organization_id = %(organization_id_1)s::UUID "
                "AND compute_lease_heartbeats.organization_id = %(organization_id_2)s::UUID "
                "AND compute_lease_heartbeats.job_id IS NULL AND compute_lease_heartbeats.reaped_at IS NOT NULL "
                "ORDER BY compute_lease_heartbeats.reaped_at, compute_lease_heartbeats.lease_id"
            ),
        )
        check(
            "N10",
            "claimed_unbeaten refuses an unknown provider",
            code(lambda: ucs.claimed_unbeaten(ClaimSession(), ctx, provider="aws"))
            == "invalid_request",
        )
    finally:
        ucs.execute_tenant_scoped, ucs.write_audit_event = saved

    # The binding maps refusals to HeartbeatRefused.
    binding = ucb.SqlUnbeatenClaims.__new__(ucb.SqlUnbeatenClaims)

    def refusing(work):
        raise ucs.UnbeatenClaimError("lease_has_heartbeat")

    binding._run = refusing
    for call in (
        lambda: binding.claim_unbeaten(uuid.uuid4(), "local_nvidia"),
        lambda: binding.claimed_unbeaten("local_nvidia"),
    ):
        try:
            call()
            mapped = None
        except wh.HeartbeatRefused as exc:
            mapped = exc.code
        check(
            "N11",
            "the binding turns a claim refusal into HeartbeatRefused with the same code",
            mapped == "lease_has_heartbeat",
        )
    binding._run = lambda work: ucs.ClaimedLease("l", "local_nvidia", "h", 1)
    check(
        "N12",
        "the binding returns the claimed lease",
        binding.claim_unbeaten(uuid.uuid4(), "local_nvidia").lease_id == "l",
    )
    binding._run = lambda work: [ucs.ClaimedLease("l", "local_nvidia", "h", 1)]
    check(
        "N12b",
        "the binding returns the claimed list",
        [c.lease_id for c in binding.claimed_unbeaten("local_nvidia")] == ["l"],
    )

    # The CLI's store factory.
    check(
        "N13", "no database: the claim store is None", worker._sql_unbeaten_claims({}, org) is None
    )
    built = worker._sql_unbeaten_claims({"SOVRA_DATABASE_URL": "sqlite://"}, org)
    check(
        "N14",
        "with a database: FTF-0802's store plus the claims, for this organization, a sweep request id",
        isinstance(built, ucb.SqlUnbeatenClaims)
        and built._context.organization_id == org
        and built._actor.request_id.startswith("sweep-")
        and len(built._actor.request_id) > len("sweep-"),
    )

    # The local sweep's edges.
    a = str(uuid.uuid4())
    w = world()
    claims = Claims(unbeaten=[a], holders={a: ["holder-a", "active"]})
    port = LocalPort(claims.holders)
    alerts = Alerts(fail=True)
    calls = []

    def late_list(provider):
        calls.append("list")
        raise RuntimeError("db down")

    claims.claimed_unbeaten = late_list
    result = asyncio.run(
        sw.sweep_local(
            (t4.ORG,),
            request_id="r",
            claims_for=lambda o: claims,
            port_for=lambda o: port,
            store_for=lambda o: w.store,
            alerts=alerts,
            termination_alerts=w.termination_alerts,
            sleep=_no_sleep,
        )
    )
    r = result.organizations[0][1]
    check(
        "N15",
        "a pass BLOCKED after a claim keeps its findings, its provider and the undelivered alert",
        (r.status, r.code, r.provider, r.alerts_undelivered)
        == ("BLOCKED", "lease_store_unavailable", "local_nvidia", 1)
        and r.to_dict()["provider"] == "local_nvidia",
    )
    claims = Claims(unbeaten=[a], lost={a: "lease_has_heartbeat"}, holders={a: ["h", "active"]})
    claims.fail = "claimed"
    result, *_ = local([t4.ORG], claims=claims, port=LocalPort(claims.holders))
    r = result.organizations[0][1]
    check(
        "N15b",
        "a pass BLOCKED after a lost claim keeps that finding and terminated nothing",
        r.status == "BLOCKED"
        and [(f.lease_id, f.classification) for f in r.findings] == [(a, "claim_lost")]
        and r.terminations == (),
    )
    claims = Claims(unbeaten=[a], lost={a: "lease_has_heartbeat"}, holders={a: ["h", "active"]})
    result, w, *_ = local(
        [t4.ORG], claims=claims, port=LocalPort(claims.holders), alerts=Alerts(fail=True)
    )
    r = result.organizations[0][1]
    check(
        "N16",
        "a SWEPT pass: code 'swept', its findings, and nothing undelivered when nothing alerted",
        (r.status, r.code, r.alerts_undelivered, r.terminations) == ("SWEPT", "swept", 0, ())
        and [f.classification for f in r.findings] == ["claim_lost"],
    )
    claims = Claims(unbeaten=[a], holders={a: ["h", "active"]})
    result, w, *_ = local(
        [t4.ORG], claims=claims, port=LocalPort({a: ["other", "active"]}), alerts=Alerts(fail=True)
    )
    r = result.organizations[0][1]
    check(
        "N17",
        "a SWEPT pass whose alert could not be delivered counts it, and keeps its termination",
        r.status == "SWEPT" and r.alerts_undelivered == 1 and len(r.terminations) == 1,
    )
    for name in ("unbeaten", "claimed_unbeaten"):
        for value, blocked in (
            ((), True),
            ([], False),
            ([str(uuid.uuid4())] * sw.MAX_ACTIVE_LEASES, False),
        ):
            claims = Claims()
            if name == "unbeaten":
                claims.unbeaten = lambda provider, value=value: value
                claims.claim_unbeaten = lambda lease_id, provider: None
            else:
                claims.claimed_unbeaten = lambda provider, value=value: [] if value == [] else value
            if name == "claimed_unbeaten" and value and not isinstance(value, tuple):
                value = [types.SimpleNamespace(lease_id=x, holder_ref="h") for x in value]
                claims.claimed_unbeaten = lambda provider, value=value: value
                port = LocalPort({x.lease_id: ["h", "active"] for x in value})
            else:
                port = LocalPort({})
            result, *_ = local([t4.ORG], claims=claims, port=port)
            got = result.organizations[0][1].status
            check(
                "N18",
                f"{name} as {type(value).__name__} of {len(value)}: {'BLOCKED' if blocked else 'read'}",
                (got == "BLOCKED") is blocked,
            )
    result, *_ = local([t4.ORG], claims_for=lambda o: None, port_for=lambda o: LocalPort({}))
    check(
        "N19",
        "no claim store alone (the provider and record store exist): BLOCKED lease_store_unavailable",
        result.organizations[0][1].code == "lease_store_unavailable",
    )
    check(
        "N20",
        "a pass that swept an organization reads SWEPT",
        local([t4.ORG])[0].to_dict()["status"] == "SWEPT",
    )
    failing = Claims()
    failing.fail = "unbeaten"
    one_blocked = asyncio.run(
        sw.sweep_local(
            (t4.ORG, t4.OTHER_ORG),
            request_id="sweep-local-n20b",
            claims_for=lambda o: failing if o == t4.OTHER_ORG else Claims(),
            port_for=lambda o: LocalPort({}),
            store_for=lambda o: MemStore(),
            alerts=Alerts(),
            termination_alerts=Alerts(),
            sleep=_no_sleep,
        )
    )
    check(
        "N20b",
        "one configured organization BLOCKED makes the pass read BLOCKED (the other SWEPT)",
        one_blocked.to_dict()["status"] == "BLOCKED"
        and [r.status for _o, r in one_blocked.organizations] == ["SWEPT", "BLOCKED"],
    )

    # The CLI bounds, exactly.
    saved_cli = {n: getattr(worker, n) for n in (*CLI_SAVED, "UNBEATEN_CLAIMS", "LEASE_STORE")}
    try:
        worker.UNBEATEN_CLAIMS = lambda environ, o: Claims()
        worker.LEASE_STORE = lambda environ, o: object()
        worker.RECONCILIATION_STORE = lambda environ, o, scope: MemStore()

        async def nap(seconds):
            return None

        worker.SWEEP_SLEEP = nap

        def rc_of(*argv):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return worker.main(
                    ["device-lease", "sweep", "--organization-id", t4.ORG, *argv], env={}
                )

        saved_max = sw.MAX_PASSES
        sw.MAX_PASSES = 2
        try:
            bounds = (rc_of("--passes", "2", "--every", "10"), rc_of("--passes", "3"))
        finally:
            sw.MAX_PASSES = saved_max
        check(
            "N21",
            "the bounds are inclusive: 10 s, 3600 s, MAX_PASSES and one attempt run; one more pass does not",
            (
                rc_of("--every", "10"),
                rc_of("--every", "3600"),
                rc_of("--max-attempts", "1"),
                *bounds,
            )
            == (0, 0, 0, 0, 2),
        )
    finally:
        for name, value in saved_cli.items():
            setattr(worker, name, value)


# --- O: the deployment binds each kube context to its organizations (Control-plane ruling) ------


def _sweep_help() -> str:
    import argparse

    def sub(parser: argparse.ArgumentParser, name: str):
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction) and name in action.choices:
                return action, action.choices[name]
        raise AssertionError(name)

    _, byoc = sub(worker._parser(), "byoc-kubernetes")
    action, _ = sub(byoc, "sweep")
    return next(c.help for c in action._choices_actions if c.dest == "sweep") or ""


def attacker() -> ClusterK8s:
    """Another tenant's cluster (or a proxy) that answers exactly like the victim's: the same
    kube-system UID and a namespace of the same name labelled with the victim's organization and
    project, but no Job. Labels and the UID are data the customer controls."""
    return ClusterK8s()


def two_passes(w: World, *targets, **kwargs):
    first = clusters(w, *targets, **kwargs)
    return first, clusters(w, *targets, absent=first.absent, **kwargs)


def section_o() -> None:
    # O1: the certifier's attack. The victim (t4.ORG) runs its Job in its own cluster; a context
    # bound only to OTHER_ORG reports the victim's UID and a namespace labelled as the victim.
    w = cluster_world()
    mine = job(w)
    first, second = two_passes(
        w, Target(w.k, orgs=(t4.ORG,)), Target(attacker(), orgs=(t4.OTHER_ORG,))
    )
    check(
        "O1",
        "a context not bound to the victim's organization never reaches its stores: after two "
        "passes the victim's running lease is active, no record is written, the scope is counted "
        "and alerted scope_org_not_bound, and only the victim's own scope was visited",
        w.leases.rows[mine.lease_record_id].state == "active"
        and not w.store.rows
        and mine.job_name in w.k.jobs
        and (first.unbound_org_scopes, second.unbound_org_scopes) == (1, 1)
        and first.alerts.count("scope_org_not_bound") == 1
        and [(s.cluster, classes(s.result)) for s in second.scopes] == [(0, ["in_use"])]
        and second.needs_attention
        and second.to_dict()["unbound_org_scopes"] == 1
        and all(
            (a.organization_id, a.project_id, a.lease_id) == (None, None, None)
            for a in w.alerts.raised
            if a.code == "scope_org_not_bound"
        ),
    )
    # O2: the same attack with the victim's organization bound to the hostile context (the check
    # removed): the victim's running lease IS released. The proof above can fail.
    w = cluster_world()
    mine = job(w)
    first, second = two_passes(
        w, Target(w.k, orgs=(t4.ORG,)), Target(attacker(), orgs=(t4.OTHER_ORG, t4.ORG))
    )
    check(
        "O2",
        "positive control: bound to the victim, the hostile context releases its running lease "
        "(the attack is real; O1 is the binding check)",
        w.leases.rows[mine.lease_record_id].state == "released"
        and "stale_lease_cleared" in [c for s in second.scopes for c in classes(s.result)],
    )
    # O3: a context bound to no organization is BLOCKED before anything is read from it.
    for orgs, why in (
        (frozenset(), "an empty binding"),
        ({t4.ORG}, "a binding that is not a frozenset"),
        (None, "no binding attribute"),
    ):
        w = cluster_world()
        job(w)
        target = Target(w.k)
        if orgs is None:
            del target.organizations
        else:
            target.organizations = orgs
        w.k.calls.clear()
        result = clusters(w, target)
        check(
            "O3",
            f"{why}: the cluster is BLOCKED with context_not_bound, nothing is read from it",
            (result.blocked_clusters, result.alerts, result.scopes)
            == (1, ("context_not_bound",), ())
            and not w.k.calls
            and result.needs_attention,
        )
    # O4: one bound and one unbound context: the bound one is still swept.
    w = cluster_world()
    job(w)
    unbound = Target(attacker(), orgs=())
    result = clusters(w, unbound, Target(w.k, orgs=(t4.ORG,)))
    check(
        "O4",
        "an unbound context does not stop a bound one: one cluster BLOCKED, the other swept",
        result.blocked_clusters == 1
        and [(s.cluster, classes(s.result)) for s in result.scopes] == [(1, ["in_use"])]
        and not unbound.k.calls,
    )

    saved = {n: getattr(worker, n) for n in CLI_SAVED}
    try:
        # O5: the attack end to end through the CLI's deployment configuration.
        w = cluster_world()
        mine = job(w)
        hostile = attacker()
        rc, lines, events, *_ = run_sweep_cli(
            w.k,
            "--passes",
            "2",
            "--every",
            "10",
            "--bind",
            f"victim={t4.ORG}",
            "--bind",
            f"hostile={t4.OTHER_ORG}",
            contexts=("victim", "hostile"),
            bind=None,
            by_context={"victim": w.k, "hostile": hostile},
        )
        check(
            "O5",
            f"the CLI: --bind keeps the hostile context away from the victim; exit 3, the lease "
            f"active, scope_org_not_bound alerted on both passes ({rc})",
            rc == 3
            and w.leases.rows[mine.lease_record_id].state == "active"
            and [line["unbound_org_scopes"] for line in lines[:2]] == [1, 1]
            and [e.get("code") for e in events if e.get("event") == "sweeper_alert"]
            == ["scope_org_not_bound", "scope_org_not_bound"],
        )
        w = cluster_world()
        mine = job(w)
        rc, lines, *_ = run_sweep_cli(
            w.k,
            "--passes",
            "2",
            "--every",
            "10",
            "--bind",
            f"victim={t4.ORG}",
            "--bind",
            f"hostile={t4.OTHER_ORG},{t4.ORG}",
            contexts=("victim", "hostile"),
            bind=None,
            by_context={"victim": w.k, "hostile": attacker()},
        )
        check(
            "O5b",
            "positive control through the CLI: a hostile context bound to the victim releases it",
            w.leases.rows[mine.lease_record_id].state == "released",
        )
        # O6: a configured context with no binding.
        w = cluster_world()
        job(w)
        w.k.calls.clear()
        rc, lines, events, *_ = run_sweep_cli(w.k, bind=None)
        check(
            "O6",
            "a configured context with no binding: exit 3, BLOCKED, context_not_bound, nothing read",
            rc == 3
            and lines[0]["status"] == "BLOCKED"
            and lines[0]["blocked_clusters"] == 1
            and [e.get("code") for e in events if e.get("event") == "sweeper_alert"]
            == ["context_not_bound"]
            and not w.k.calls,
        )
        # O7: the binding configuration is checked exactly.
        for flags, why in (
            (("--bind", f"other={t4.ORG}"), "a binding of an unconfigured context"),
            (("--bind", t4.ORG), "a binding with no '='"),
            (
                ("--bind", f"kind-x={t4.ORG}", "--bind", f"kind-x={t4.OTHER_ORG}"),
                "a context bound twice",
            ),
            (("--bind", "kind-x=not-a-uuid"), "a malformed organization id"),
            (("--bind", f"kind-x={t4.ORG.replace('-', '')}"), "a non-canonical organization id"),
            (("--bind", f"kind-x={t4.ORG},{t4.ORG}"), "an organization bound twice"),
            (("--bind", "kind-x="), "an empty organization list"),
            (
                ("--bind", f"kind-x={t4.ORG}, {t4.OTHER_ORG}"),
                "an organization id padded with a space",
            ),
            (("--bind", f"kind-x={t4.ORG} "), "an organization id with a trailing space"),
        ):
            rc, lines, *_ = run_sweep_cli(ClusterK8s(), *flags, bind=None)
            check("O7", f"{why} is a usage error", rc == 2 and not lines)
        w = cluster_world()
        job(w)
        rc, lines, *_ = run_sweep_cli(
            w.k, bind=None, env={worker.SWEEP_BINDINGS_ENV: f"kind-x={t4.OTHER_ORG};"}
        )
        check(
            "O8",
            "SOVRA_SWEEP_BINDINGS binds when no --bind is given (here: not the scope's org)",
            rc == 3 and lines[0]["unbound_org_scopes"] == 1 and not lines[0]["scopes"],
        )
        for padded in (f" kind-x={t4.ORG};", f"kind-x={t4.ORG} ;"):
            w = cluster_world()
            job(w)
            rc, lines, *_ = run_sweep_cli(w.k, bind=None, env={worker.SWEEP_BINDINGS_ENV: padded})
            check(
                "O8c",
                f"a SOVRA_SWEEP_BINDINGS entry is trimmed on both sides ({padded!r})",
                rc == 0 and scope_counts(lines[0])["in_use"] == 1,
            )
        w = cluster_world()
        job(w)
        rc, lines, *_ = run_sweep_cli(
            w.k,
            "--bind",
            f"kind-x={t4.ORG}",
            "--bind",
            f"Kind-x={t4.ORG}",
            contexts=("kind-x", "Kind-x"),
            bind=None,
        )
        check(
            "O8d",
            "context names are exact: kind-x and Kind-x are two contexts, each bound once",
            rc == 0 and lines[0]["blocked_clusters"] == 0,
        )
        w = cluster_world()
        job(w)
        rc, lines, *_ = run_sweep_cli(
            w.k,
            "--bind",
            f"kind-x={t4.OTHER_ORG},{t4.ORG}",
            bind=None,
            env={worker.SWEEP_BINDINGS_ENV: f"kind-x={t4.OTHER_ORG}"},
        )
        check(
            "O8b",
            "--bind wins over SOVRA_SWEEP_BINDINGS, and a context may serve several organizations",
            rc == 0 and scope_counts(lines[0])["in_use"] == 1,
        )
        # O9: stale-lease clearing needs a long-lived run.
        w = cluster_world()
        mine = job(w)
        gone(w, mine)
        rc, lines, *_ = run_sweep_cli(w.k)
        rc2, lines2, *_ = run_sweep_cli(w.k, "--passes", "2", "--every", "10")
        check(
            "O9",
            "--passes 1 says stale leases are report-only; a run of two or more passes clears them",
            lines[-1]["stale_leases"] == "report_only"
            and lines2[-1]["stale_leases"] == "cleared_when_absent_twice"
            and w.leases.rows[mine.lease_record_id].state == "released",
        )
        check(
            "O9b",
            "the sweep help says stale-lease clearing needs a long-lived run and that --passes 1 "
            "is report-only",
            all(
                phrase in " ".join(_sweep_help().split())
                for phrase in (
                    "absent on two consecutive passes of one run",
                    "run long-lived (--passes N --every SECONDS)",
                    "with --passes 1 stale leases are report-only",
                    "whose organization is bound to its context",
                )
            ),
        )
    finally:
        for name, value in saved.items():
            setattr(worker, name, value)

    # O10: an unsigned Job carrying an active lease's label keeps it from release, never silently.
    w = cluster_world()
    mine = job(w)
    fake = json.loads(json.dumps(job_named(w, mine)))
    gone(w, mine)
    fake["metadata"]["name"] = "sovra-job-lookalike00000"
    fake["metadata"]["annotations"].pop(bk.IDENTITY_ANNOTATION)
    w.k.jobs[fake["metadata"]["name"]] = fake
    first, second = two_passes(w, Target(w.k))
    raised = [(a.code, a.lease_id) for a in w.alerts.raised]
    check(
        "O10",
        "an unsigned Job with an active lease's label: the lease is skipped on both passes (not "
        "released), and each pass alerts unsigned_job_claims_lease with that lease",
        w.leases.rows[mine.lease_record_id].state == "active"
        and classes(second.scopes[0].result) == ["unowned"]
        and raised.count(("unsigned_job_claims_lease", mine.lease_id)) == 2
        and not deletes(w),
    )
    w = cluster_world()
    mine = job(w)
    clusters(w)
    check(
        "O10b",
        "a signed Job of the lease alone raises no unsigned_job_claims_lease",
        "unsigned_job_claims_lease" not in [a.code for a in w.alerts.raised],
    )

    # O13: ruling (i) at the provider: a released lease is final for its Job.
    w = cluster_world()
    mine = job(w)
    release(w, mine)
    again = t4.provider(w.k).provision_now(t4.request(holder_ref="holder-1"))
    check(
        "O13",
        "provision replaying a Job whose newest lease is released is refused lease_not_active; "
        "no lease is acquired and the Job is left to the sweep",
        (getattr(again, "status", None), getattr(again, "code", None))
        == ("REFUSED", "lease_not_active")
        and len(w.leases.rows) == 1
        and not [c for c in w.leases.calls if c[0] == "acquire"][1:]
        and mine.job_name in w.k.jobs,
    )
    w = cluster_world()
    mine = job(w)
    replay = t4.provider(w.k).provision_now(t4.request(holder_ref="holder-1"))
    check(
        "O13b",
        "a replay of a Job whose lease is still active is unchanged: the same lease, replayed",
        getattr(replay, "replayed", None) is True
        and getattr(replay, "lease_record_id", None) == mine.lease_record_id,
    )
    # Released between the provider's read and its acquire: the new lease is given back.
    w = cluster_world()
    mine = job(w)
    original_acquire = w.leases.acquire

    def release_then_acquire(holder_ref, resource_id, scope_digest=None):
        release(w, mine)
        return original_acquire(holder_ref, resource_id, scope_digest)

    w.leases.acquire = release_then_acquire
    raced = t4.provider(w.k).provision_now(t4.request(holder_ref="holder-1"))
    check(
        "O13c",
        "released between the read and the acquire: the newly written lease is released again "
        "and the replay is refused lease_not_active (no active lease on the Job)",
        (getattr(raced, "status", None), getattr(raced, "code", None))
        == ("REFUSED", "lease_not_active")
        and len(w.leases.rows) == 2
        and all(r.state == "released" for r in w.leases.rows.values()),
    )
    w.leases.acquire = original_acquire
    after = clusters(w)
    check(
        "O13e",
        "the Job left behind by that race (signed lease and newer lease both released) is an "
        "orphan for the next sweep: deleted, verified, CLEARED (never lease_superseded forever)",
        [classes(s.result) for s in after.scopes] == [["orphan_cleared"]]
        and mine.job_name not in w.k.jobs
        and [r.state for r in w.store.rows.values()] == ["CLEARED"],
    )
    w = cluster_world()
    mine = job(w)
    release(w, mine)
    original_find = w.leases.find
    w.leases.find = lambda resource_id: dataclasses.replace(
        original_find(resource_id), resource_id=str(uuid.uuid4())
    )
    odd = clusters(w)
    check(
        "O13f",
        "a lease store that answers for another Job is never authority: the scope is BLOCKED "
        "(lease_store_unavailable), nothing deleted",
        [s.result.status for s in odd.scopes] == ["BLOCKED"]
        and mine.job_name in w.k.jobs
        and not deletes(w),
    )

    # O15: the rest of _existing, pinned here (CI mutates the function with this proof alone).
    def replay_after(tamper):
        w = cluster_world()
        mine = job(w)
        tamper(w, job_named(w, mine))
        before = [c for c in w.leases.calls if c[0] == "acquire"]
        got = t4.provider(w.k).provision_now(t4.request(holder_ref="holder-1"))
        acquired = [c for c in w.leases.calls if c[0] == "acquire"][len(before) :]
        return got, acquired, w

    def outcome(got):
        return (getattr(got, "status", None), getattr(got, "code", None))

    def fingerprint(w, j):
        j["metadata"]["annotations"][bk.FINGERPRINT_ANNOTATION] = "0" * 64

    def unsigned(w, j):
        j["metadata"]["annotations"].pop(bk.IDENTITY_ANNOTATION)

    def store_down(w, j):
        w.leases.fail = RuntimeError("db down")

    for tamper, expected, why in (
        (
            fingerprint,
            ("REFUSED", "holder_conflict"),
            "a Job of the holder's name with another "
            "fingerprint (owned, canonical lease) is the holder's different job",
        ),
        (
            unsigned,
            ("REFUSED", "holder_conflict"),
            "a Job of the holder's name without a valid " "signed identity is never re-adopted",
        ),
        (
            store_down,
            ("BLOCKED", "lease_store_unavailable"),
            "a lease store that refuses the " "re-adoption's acquire is BLOCKED, never a replay",
        ),
    ):
        got, acquired, w = replay_after(tamper)
        check(
            "O15",
            f"{why}: {expected[1]}",
            outcome(got) == expected
            and (tamper is store_down or not acquired)
            and getattr(got, "replayed", None) is None,
        )

    # Advisory A1: the two-pass memory is per (organization, scope). A hostile context bound to
    # its own organization reporting the victim's UID and namespace name cannot reset it.
    w = cluster_world()
    mine = job(w)
    gone(w, mine)
    hostile = attacker()
    hostile.namespace = json.loads(json.dumps(hostile.namespace))
    hostile.namespace["metadata"]["labels"][bk.ORGANIZATION_LABEL] = t4.OTHER_ORG
    targets = (Target(w.k, orgs=(t4.ORG,)), Target(hostile, orgs=(t4.OTHER_ORG,)))
    theirs = with_list_active(t4.leases_of(hostile))
    first, second = two_passes(
        w, *targets, leases_for=lambda org: w.leases if org == t4.ORG else theirs
    )
    check(
        "O14",
        "a same-digest scope of another organization listed after the victim's does not erase "
        "the victim's two-pass memory: its stale lease is released on the second pass",
        w.leases.rows[mine.lease_record_id].state == "released"
        and "stale_lease_cleared" in [c for s in second.scopes for c in classes(s.result)],
    )
    w = cluster_world()
    job(w)
    w.leases.find = lambda resource_id: (_ for _ in ()).throw(RuntimeError("db down"))
    calls_before = len(w.leases.calls)
    blocked = t4.provider(w.k).provision_now(t4.request(holder_ref="holder-1"))
    check(
        "O13d",
        "an unreadable lease never re-adopts: BLOCKED lease_store_unavailable, nothing acquired",
        (getattr(blocked, "status", None), getattr(blocked, "code", None))
        == ("BLOCKED", "lease_store_unavailable")
        and not [c for c in w.leases.calls[calls_before:] if c[0] == "acquire"],
    )

    # O11: a credential plugin or token refresh that failed is lost credentials, not reachability.
    for stderr, alerted in (
        (
            "E1202 memcache.go:265] couldn't get current server API group list\n"
            "Unable to connect to the server: getting credentials: exec: executable aws failed "
            "with exit code 255",
            "credentials_lost",
        ),
        ("error: the server has asked for the client to provide credentials", "credentials_lost"),
        (
            "Unable to connect to the server: failed to refresh token: invalid_grant",
            "credentials_lost",
        ),
        (
            "Unable to connect to the server: oauth2: cannot fetch token: 400 Bad Request",
            "credentials_lost",
        ),
        (
            "Unable to connect to the server: dial tcp 10.0.0.1:443: connect: connection refused",
            "cluster_unreachable",
        ),
    ):
        w = cluster_world()
        job(w)
        w.k.fail["namespaces"] = t4.R(1, "", stderr)
        result = clusters(w)
        check(
            "O11",
            f"discovery failing with {stderr.splitlines()[-1][:48]!r} alerts {alerted}",
            (result.blocked_clusters, result.alerts) == (1, (alerted,)),
        )
    w = cluster_world()
    job(w)
    w.k.fail["jobs"] = t4.R(
        1, "", "Unable to connect to the server: getting credentials: exec: plugin"
    )
    found = bk.discover_sweep_scopes(w.k)
    check(
        "O11b",
        "the scope's own inventory read maps a failed credential plugin to cluster_permission_denied",
        getattr(t4.provider(w.k).sweep_inventory_now(), "code", None) == "cluster_permission_denied"
        and isinstance(found, bk.SweepDiscovery),
    )
    check(
        "O12",
        "the three new alert codes are closed codes of the sweeper and the telemetry kind",
        {"context_not_bound", "scope_org_not_bound", "unsigned_job_claims_lease"}
        <= set(sw.ALERT_CODES)
        and cft.SWEEPER_ALERT_CODES == sw.ALERT_CODES,
    )


def main() -> None:
    for section in (
        section_a,
        section_b,
        section_c,
        section_d,
        section_e,
        section_f,
        section_g,
        section_h,
        section_i,
        section_j,
        section_k,
        section_l,
        section_m,
        section_n,
        section_o,
    ):
        section()
    print(f"\n{_count - len(_failures)}/{_count} checks passed")
    if _failures:
        for f in _failures:
            print("FAILED:", f)
        sys.exit(1)


if __name__ == "__main__":
    main()
