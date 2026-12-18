#!/usr/bin/env python3
"""FTF-0808-F2 -- provision's own unverified cleanup leaves an honest reconciliation record
(FTF-0808-F1 certification, ruling (b); FTF-0809-P2a advisory; Control-plane plan approved
2026-12-02), and the sweeper's unknown-scope scan no longer goes quiet when another context is
blocked (FTF-0809-P2a certification advisory (1)).

workers/training/byoc_kubernetes_provider.py (`_record_unverified`, `_write_unverified_record`):
  P   provision creates a Job, then cannot verify its own cleanup on any of the three paths (the
      read-back is unreadable, the live template drifted, the lease was released during the
      create). The result stays BLOCKED `termination_unverified`, and the tenant's record of the
      lease, in the lease's own scope, is left RECONCILIATION_REQUIRED with the charge open and one
      `reconciliation_alert`; the detail names the key. Prior state of key `org/<lease>/<lease>`:
        absent                        -> written RECONCILIATION_REQUIRED
        TERMINATING / REQUIRED        -> moved to RECONCILIATION_REQUIRED (the store's update)
        CLEARED                       -> never rewritten; ONE distinct key `org/<Job name>/<lease>`
                                         is written, and reused while open; a cleared distinct
                                         record gets no third key (`record_unwritten`)
      No store, a failing store, or a running event loop: `record_unwritten` and an alert.
workers/training/orphan_resource_sweeper.py:
  S   a listed orphan whose lease record replays CLEARED but whose distinct-key record is open is
      terminated under that key, with the per-attempt authority guard, until CLEARED. Absent,
      cleared or unreadable distinct record: today's `cleared_but_present` (alerted, no delete).
      Not listed: the `list_open` re-drive clears it without a delete.
  U   the `lease_scope_unknown` scan runs for every organization whose bound contexts were all
      read, even when another context is blocked or unbound; the pass stays BLOCKED (exit 3).
  M   each check above shown RED on a mutant of the production line it pins.

The Postgres half (tests/integration/test_ftf_0808_f2_records.py): the 0052 trigger refuses a
rewrite of the CLEARED record; the distinct key passes its CHECK and row-level security as the
application role; another organization can neither read nor write it.

Run: `uv run python3 tests/tasks/test_ftf_0808_f2.py`
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import io
import sys
import uuid
import warnings
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.__main__ as worker_main  # noqa: E402
import workers.training.byoc_kubernetes_provider as bk  # noqa: E402
import workers.training.orphan_resource_sweeper as sw  # noqa: E402
import workers.training.verified_termination as vt  # noqa: E402

REAL_BK = bk

CID = "FTF-0808-F2"
CHECKS = [0]
FAILURES: list[str] = []


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


t9 = _load("t0809_for_0808f2", "tests/tasks/test_ftf_0809.py")
t4 = t9.t4
ORG, PROJ = t4.ORG, t4.PROJ


class FencedStore:
    """FTF-0808's ReconciliationStore with the durable store's write rules (FTF-0808-P2, 0052):
    a write needs a read of its key first; the first write of a key read absent inserts, later
    writes update at the generation read; a CLEARED record and a record's identity are final
    (the trigger's `compute_reconciliation_record_fenced`); the key is `org/<job>/<lease>`."""

    def __init__(self) -> None:
        self.rows: dict[str, vt.ReconciliationRecord] = {}
        self.gen: dict[str, int] = {}
        self.seen: dict[str, int] = {}
        self.writes: list[vt.ReconciliationRecord] = []
        self.fail_read = False
        self.fail_write = False

    def seed(self, record: vt.ReconciliationRecord) -> None:
        self.rows[record.key] = record
        self.gen[record.key] = 1

    async def read(self, key: str) -> vt.ReconciliationRecord | None:
        if self.fail_read:
            raise RuntimeError("store down")
        self.seen[key] = self.gen.get(key, 0)
        return self.rows.get(key)

    async def write(self, record: vt.ReconciliationRecord) -> None:
        if self.fail_write:
            raise RuntimeError("store down")
        if record.key != f"{record.organization_id}/{record.job_id}/{record.lease_id}":
            raise RuntimeError("invalid_request")
        seen = self.seen.get(record.key)
        if seen is None:
            raise RuntimeError("record_not_read")
        old = self.rows.get(record.key)
        if old is not None:
            identity = ("project_id", "job_id", "lease_id", "provider")
            if old.state == vt.CLEARED or any(
                getattr(old, f) != getattr(record, f) for f in identity
            ):
                raise RuntimeError("compute_reconciliation_record_fenced")
        if self.gen.get(record.key, 0) != seen:
            raise RuntimeError("record_conflict")
        self.rows[record.key] = record
        self.gen[record.key] = seen + 1
        self.seen[record.key] = seen + 1
        self.writes.append(record)

    async def list_open(self, provider: str) -> list[vt.ReconciliationRecord]:
        if self.fail_read:
            raise RuntimeError("store down")
        return [r for r in self.rows.values() if r.provider == provider and r.state != vt.CLEARED]


def rec(lease: str, state: str, job: str | None = None, **over: Any) -> vt.ReconciliationRecord:
    job = job or lease
    base: dict[str, Any] = {
        "key": f"{ORG}/{job}/{lease}",
        "organization_id": ORG,
        "project_id": PROJ,
        "job_id": job,
        "lease_id": lease,
        "provider": "byoc_kubernetes",
        "state": state,
        "attempts": 1,
        "last_code": "verified_absent" if state == vt.CLEARED else "intent",
        "pending_charges_open": state != vt.CLEARED,
        "request_id": "req-prior",
    }
    base.update(over)
    return vt.ReconciliationRecord(**base)


def prov(k: Any, store: Any = None, leases: Any = None, events: list | None = None, **kw: Any):
    """FTF-0804's scripted provider (t4.provider) with the F2 record store factory. `store` is a
    store (bound to every scope) or the string "none" (no factory configured)."""
    scopes: list[str] = []

    def store_for(scope: str) -> Any:
        scopes.append(scope)
        return store

    sink = events.append if events is not None else (lambda event: None)
    p = bk.BYOCKubernetesProvider(
        kubectl=k,
        organization_id=ORG,
        project_id=PROJ,
        namespace=t4.NS,
        admission=t4.policy(),
        clock=t4.Clock(),
        admit=t4.Admit(),
        controls=t4.Controls(),
        events=sink,
        job_leases=t4.leases_of(k) if leases is None else leases,
        identity_key=t4.IDENTITY_KEY,
        reconciliation_store_for=None if store == "none" else store_for,
        **kw,
    )
    p.scopes = scopes  # type: ignore[attr-defined]
    return p


class DuringCreate(t4.FakeK8s):  # type: ignore[name-defined]
    """A cluster that runs `hook()` while it answers the create (after the Job exists)."""

    def __init__(self) -> None:
        super().__init__()
        self.during_create: Any = None

    def __call__(self, args, *, stdin=None, timeout=60.0):
        result = super().__call__(args, stdin=stdin, timeout=timeout)
        if list(args)[:1] == ["create"] and self.during_create is not None:
            hook, self.during_create = self.during_create, None
            hook()
        return result


class ReadBackFails(t4.FakeK8s):  # type: ignore[name-defined]
    """The created Job cannot be read back (FTF-0804 Q35b)."""

    def __init__(self) -> None:
        super().__init__()
        self.creates = 0

    def __call__(self, args, *, stdin=None, timeout=60.0):
        if "create" in args:
            self.creates += 1
        if "get" in args and "job" in args and self.creates and self.read_back_fails:
            return t4.R(1, "", "The connection to the server was refused")
        return super().__call__(args, stdin=stdin, timeout=timeout)

    read_back_fails = True


def lease_of(k: Any) -> str:
    return next(iter(k.jobs.values()))["metadata"]["labels"][bk.LEASE_LABEL]


def job_name(k: Any) -> str:
    return next(iter(k.jobs.values()))["metadata"]["name"]


def release_lease(k: Any, lease_id: str) -> None:
    leases = t4.leases_of(k)
    row = [r for r in leases.rows.values() if r.resource_id == lease_id][-1]
    leases.rows[row.lease_record_id] = dataclasses.replace(row, state="released")


def drifting() -> Any:
    k = t4.FakeK8s()
    k.create_mutate = lambda j: j["spec"]["template"]["spec"].update({"hostPID": True})
    k.delete_keeps = True
    return k


def fenced_after_create(before: Any = None) -> Any:
    """The lease is released during the create (FTF-0808-F1 W2); `before(lease)` runs first --
    e.g. a verified termination's CLEARED record in the acquire-to-create window."""
    k = DuringCreate()
    k.delete_keeps = True

    def hook() -> None:
        lease = lease_of(k)
        if before is not None:
            before(lease)
        release_lease(k, lease)

    k.during_create = hook
    return k


def read_back() -> Any:
    k = ReadBackFails()
    k.delete_keeps = True
    return k


PATHS = (
    ("read-back", read_back, "could not be read back"),
    ("drift", drifting, "job template mutated"),
    ("fence", fenced_after_create, "cleanup unverified"),
)
# The cleanup path the evidence names for each of the three.
PATH_OF = {"read-back": "read_back", "drift": "template_drift", "fence": "lease_fence"}
_UNUSED = ()


def no_events() -> list[Any]:
    return []


def ev(result: Any) -> dict:
    return dict(getattr(result, "evidence", {}).get("reconciliation_record") or {})


def alerts_of(events: list) -> list[dict]:
    return [dict(e.fields) for e in events if e.kind == "reconciliation_alert"]


def lease_scope(k: Any, lease: str) -> str | None:
    rows = [r for r in t4.leases_of(k).rows.values() if r.resource_id == lease]
    return rows[-1].scope_digest if rows else None


# --- P: provision's record -----------------------------------------------------------------------


def section_p(module: Any = bk) -> list[bool]:
    """Returns one flag per pinned outcome (M runs this on mutants)."""
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is REAL_BK:
            check(tag, description, condition)

    for label, make, phrase in PATHS:
        k, store, events = make(), FencedStore(), no_events()
        p = prov(k, store, events=events)
        result = p.provision_now(t4.request())
        lease = lease_of(k)
        key = f"{ORG}/{lease}/{lease}"
        row = store.rows.get(key)
        pin(
            f"P1 {label}",
            f"{label}: BLOCKED termination_unverified naming the record ({result})",
            t4.is_blocked(result, "termination_unverified", "provision")
            and phrase in result.detail
            and result.detail.startswith("reconciliation record open; ")
            and ev(result)
            == {"key": key, "state": vt.RECONCILIATION_REQUIRED, "path": PATH_OF[label]},
        )
        pin(
            f"P2 {label}",
            f"{label}: the lease's record is RECONCILIATION_REQUIRED, charge open ({row})",
            row is not None
            and (row.state, row.pending_charges_open, row.provider)
            == (
                vt.RECONCILIATION_REQUIRED,
                True,
                "byoc_kubernetes",
            )
            and (row.project_id, row.job_id, row.lease_id, row.attempts) == (PROJ, lease, lease, 1)
            and row.last_code == "termination_blocked"
            and list(store.rows) == [key],
        )
        pin(
            f"P3 {label}",
            f"{label}: written in the lease's own scope, the Job still present",
            p.scopes == [lease_scope(k, lease)] and bool(k.jobs),
        )
        got = alerts_of(events)
        pin(
            f"P4 {label}",
            f"{label}: one reconciliation_alert termination_blocked for the lease ({got})",
            len(got) == 1
            and (got[0]["code"], got[0]["lease_id"], got[0]["job_id"], got[0]["provider"])
            == ("termination_blocked", lease, lease, "byoc_kubernetes")
            and got[0]["request_id"] == row.request_id,  # type: ignore[union-attr]
        )

    # Prior TERMINATING / REQUIRED: moved through the store's own update, never a second key.
    for prior_state in (vt.TERMINATING, vt.RECONCILIATION_REQUIRED):
        store = FencedStore()

        def seed(lease: str, state: str = prior_state, store: FencedStore = store) -> None:
            store.seed(rec(lease, state, attempts=2, request_id="req-earlier", project_id=PROJ))

        k = fenced_after_create(seed)
        result = prov(k, store).provision_now(t4.request())
        lease = lease_of(k)
        row = store.rows.get(f"{ORG}/{lease}/{lease}")
        pin(
            f"P5 {prior_state}",
            f"a {prior_state} record is moved to RECONCILIATION_REQUIRED in place ({row})",
            t4.is_blocked(result, "termination_unverified", "provision")
            and row is not None
            and (row.state, row.attempts, row.request_id)
            == (
                vt.RECONCILIATION_REQUIRED,
                3,
                "req-earlier",
            )
            and len(store.rows) == 1
            and len(store.writes) == 1,
        )

    # Prior CLEARED (the F1 race: a verified termination cleared the lease in the window): the
    # cleared record is final; ONE distinct key carries the open charge.
    holder = {"store": FencedStore()}

    def cleared(lease: str) -> None:
        holder["store"].seed(rec(lease, vt.CLEARED))

    k = fenced_after_create(cleared)
    store, events = holder["store"], no_events()
    result = prov(k, store, events=events).provision_now(t4.request())
    lease, name = lease_of(k), job_name(k)
    primary, distinct = f"{ORG}/{lease}/{lease}", f"{ORG}/{name}/{lease}"
    row = store.rows.get(distinct)
    pin(
        "P6",
        f"a CLEARED record is never rewritten ({store.rows.get(primary)})",
        store.rows[primary] == rec(lease, vt.CLEARED),
    )
    pin(
        "P7",
        f"...the open charge is under the distinct key org/<Job name>/<lease> ({row})",
        row is not None
        and (row.state, row.job_id, row.lease_id, row.project_id, row.attempts)
        == (vt.RECONCILIATION_REQUIRED, name, lease, PROJ, 1)
        and sorted(store.rows) == sorted([primary, distinct])
        and ev(result)
        == {"key": distinct, "state": vt.RECONCILIATION_REQUIRED, "path": "lease_fence"},
    )
    got = alerts_of(events)
    holder_ref = t4.request().holder_ref
    pin(
        "P8b",
        "the Job name in the alert is an opaque digest: no organization, project or holder "
        f"text ({name})",
        name.startswith(bk.JOB_NAME_PREFIX)
        and all(
            part not in name
            for text in (ORG, PROJ, holder_ref)
            for part in [text, *text.split("-")]
            if len(part) >= 4
        )
        and len(name) == len(bk.JOB_NAME_PREFIX) + 20
        and all(c in "0123456789abcdef" for c in name[len(bk.JOB_NAME_PREFIX) :]),
    )
    pin(
        "P8",
        f"...alerted under the Job name ({got})",
        [(a["code"], a["job_id"]) for a in got] == [("termination_blocked", name)],
    )

    # A second unverified cleanup of the same Job and lease reuses the open distinct record.
    holder = {"store": FencedStore()}

    def cleared_and_open(lease: str) -> None:
        holder["store"].seed(rec(lease, vt.CLEARED))
        holder["store"].seed(
            rec(lease, vt.RECONCILIATION_REQUIRED, job=bk_name(), request_id="req-distinct")
        )

    k = fenced_after_create(cleared_and_open)
    store = holder["store"]
    result = prov(k, store).provision_now(t4.request())
    lease, name = lease_of(k), job_name(k)
    row = store.rows.get(f"{ORG}/{name}/{lease}")
    pin(
        "P9",
        f"a second unverified cleanup reuses the open distinct record, never a third key ({row})",
        row is not None
        and (row.state, row.attempts, row.request_id)
        == (vt.RECONCILIATION_REQUIRED, 2, "req-distinct")
        and len(store.rows) == 2
        and len(store.writes) == 1,
    )

    # Both cleared: no third key; said and alerted.
    holder = {"store": FencedStore()}

    def both_cleared(lease: str) -> None:
        holder["store"].seed(rec(lease, vt.CLEARED))
        holder["store"].seed(rec(lease, vt.CLEARED, job=bk_name()))

    k = fenced_after_create(both_cleared)
    store, events = holder["store"], no_events()
    result = prov(k, store, events=events).provision_now(t4.request())
    pin(
        "P10",
        f"both records cleared: no third key, record_unwritten, alerted ({result})",
        t4.is_blocked(result, "termination_unverified", "provision")
        and result.detail.startswith("record_unwritten; ")
        and ev(result)
        == {
            "state": "unwritten",
            "reason": f"the record {ORG}/{bk_name()}/" f"{lease_of(k)} is already cleared",
            "path": "lease_fence",
        }
        and len(store.rows) == 2
        and not store.writes
        and [a["code"] for a in alerts_of(events)] == ["reconciliation_record_unwritten"],
    )

    # No store, a failing store, a running event loop: record_unwritten plus an alert.
    for why, store_arg, setup, reason in (
        ("no store configured", "none", None, "no reconciliation store is configured"),
        ("the factory gives no store", None, None, "no reconciliation store is configured"),
        ("the store cannot be read", FencedStore(), "fail_read", "RuntimeError"),
        ("the store cannot be written", FencedStore(), "fail_write", "RuntimeError"),
    ):
        if setup is not None:
            setattr(store_arg, setup, True)
        k, events = drifting(), no_events()
        result = prov(k, store_arg, events=events).provision_now(t4.request())
        pin(
            f"P11 {why}",
            f"{why}: BLOCKED termination_unverified, record_unwritten, alerted ({result})",
            t4.is_blocked(result, "termination_unverified", "provision")
            and result.detail.startswith("record_unwritten; ")
            and ev(result) == {"state": "unwritten", "reason": reason, "path": "template_drift"}
            and [a["code"] for a in alerts_of(events)] == ["reconciliation_record_unwritten"],
        )

    # A held lease with no stored scope (a row from before 0054; provision's acquire refuses one,
    # so this guard is driven directly): no store is built, nothing is written, alerted.
    store, events = FencedStore(), no_events()
    p = prov(t4.FakeK8s(), store, events=events)
    unscoped = bk.JobLeaseRow(
        lease_record_id=str(uuid.uuid4()),
        holder_ref="holder-x",
        resource_id="lease-x",
        state="active",
        fencing_epoch=1,
        scope_digest=None,
    )
    result = p._record_unverified(
        "sovra-job-x", "lease-x", unscoped, "cleanup unverified", "read_back"
    )
    pin(
        "P11b",
        f"a lease with no stored scope: record_unwritten, no store built, alerted ({result})",
        t4.is_blocked(result, "termination_unverified", "provision")
        and ev(result)
        == {"state": "unwritten", "reason": "the lease has no stored scope", "path": "read_back"}
        and not p.scopes
        and not store.writes
        and [a["code"] for a in alerts_of(events)] == ["reconciliation_record_unwritten"],
    )

    k, store, events = drifting(), FencedStore(), no_events()
    p = prov(k, store, events=events)

    async def inside_a_loop() -> Any:
        return p.provision_now(t4.request())

    result = asyncio.run(inside_a_loop())
    pin(
        "P12",
        f"called inside a running event loop: record_unwritten, nothing written ({result})",
        t4.is_blocked(result, "termination_unverified", "provision")
        and "running event loop" in str(ev(result).get("reason"))
        and not store.writes
        and [a["code"] for a in alerts_of(events)] == ["reconciliation_record_unwritten"],
    )
    k, store = drifting(), FencedStore()
    result = asyncio.run(prov(k, store).provision(t4.request()))
    pin(
        "P13",
        f"the async provision (a worker thread) writes the record ({result})",
        t4.is_blocked(result, "termination_unverified", "provision")
        and [r.state for r in store.rows.values()] == [vt.RECONCILIATION_REQUIRED],
    )

    def broken_sink(event: Any) -> None:
        raise RuntimeError("sink down")

    k, store = drifting(), FencedStore()
    p = prov(k, store)
    p._events = broken_sink
    result = p.provision_now(t4.request())
    pin(
        "P14",
        "a failing alert sink never changes the result or the record",
        t4.is_blocked(result, "termination_unverified", "provision")
        and [r.state for r in store.rows.values()] == [vt.RECONCILIATION_REQUIRED],
    )

    # A verified cleanup writes nothing; a successful provision writes nothing.
    for why, k in (("verified cleanup", t4.FakeK8s()), ("success", t4.FakeK8s())):
        if why == "verified cleanup":
            k.create_mutate = lambda j: j["spec"]["template"]["spec"].update({"hostPID": True})
        store, events = FencedStore(), no_events()
        result = prov(k, store, events=events).provision_now(t4.request())
        pin(
            f"P15 {why}",
            f"{why}: no record, no alert ({result})",
            not store.rows and not store.seen and not alerts_of(events),
        )
    return flags


def bk_name() -> str:
    return prov(t4.FakeK8s(), "none")._job_name(t4.request().holder_ref)


# --- S: the sweeper under the distinct key ------------------------------------------------------


def distinct_world(job_listed: bool = True, distinct_state: str | None = "open") -> Any:
    """A released lease whose own record is CLEARED (the F1 race) and whose Job was created and
    could not be removed: provision's real path leaves the distinct-key record. Returns the
    sweeper World (FencedStore), the lease id and the Job name."""
    w = t9.world()
    w.store = FencedStore()
    k = DuringCreate()
    k.delete_keeps = True
    w.k = k
    w.leases = t9.with_list_active(t4.leases_of(k))

    def window(lease: str) -> None:
        w.store.seed(rec(lease, vt.CLEARED))

    def hook() -> None:
        lease = lease_of(k)
        window(lease)
        release_lease(k, lease)

    k.during_create = hook
    result = prov(k, w.store).provision_now(t4.request())
    assert t4.is_blocked(result, "termination_unverified", "provision"), result
    lease, name = lease_of(k), job_name(k)
    if distinct_state == "cleared":
        w.store.rows[f"{ORG}/{name}/{lease}"] = rec(lease, vt.CLEARED, job=name)
    elif distinct_state is None:
        del w.store.rows[f"{ORG}/{name}/{lease}"]
        del w.store.gen[f"{ORG}/{name}/{lease}"]
    k.delete_keeps = False
    if not job_listed:
        k.jobs.clear()
    k.calls.clear()  # the provision's own failed delete is not the sweep's
    return w, lease, name


def sweep(w: Any, sweeper: Any = sw, provider: Any = None) -> Any:
    return t9.sweep(w, sweeper=sweeper, provider=provider or t4.provider(w.k))


def section_s(sweeper: Any = sw, record: bool = True) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if record and sweeper is sw and bk is REAL_BK:
            check(tag, description, condition)

    w, lease, name = distinct_world()
    primary, distinct = f"{ORG}/{lease}/{lease}", f"{ORG}/{name}/{lease}"
    result = sweep(w, sweeper)
    pin(
        "S1",
        f"an open distinct record: the Job is deleted and verified, orphan_cleared ({result})",
        t9.classes(result) == ["orphan_cleared"]
        and not w.k.jobs
        and w.store.rows[distinct].state == vt.CLEARED
        and not w.store.rows[distinct].pending_charges_open,
    )
    pin(
        "S2",
        "...the CLEARED lease record untouched, no third key, no cleared_resource_present",
        w.store.rows[primary] == rec(lease, vt.CLEARED)
        and sorted(w.store.rows) == sorted([primary, distinct])
        and "cleared_resource_present" not in result.alerts,
    )
    for why, state in (("absent", None), ("cleared", "cleared")):
        w, lease, name = distinct_world(distinct_state=state)
        result = sweep(w, sweeper)
        pin(
            f"S3 {why}",
            f"a distinct record {why}: cleared_but_present, alerted, nothing deleted ({result})",
            t9.classes(result) == ["cleared_but_present"]
            and "cleared_resource_present" in result.alerts
            and len(result.terminations) == 1  # the lease record's replay only
            and bool(w.k.jobs)
            and not t9.deletes(w),
        )
    w, lease, name = distinct_world()
    real_read = w.store.read

    async def distinct_unreadable(key: str) -> Any:
        if key.startswith(f"{ORG}/{name}/"):
            raise RuntimeError("store down")
        return await real_read(key)

    w.store.read = distinct_unreadable
    result = sweep(w, sweeper)
    pin(
        "S4",
        f"an unreadable distinct record is not open: cleared_but_present, no delete ({result})",
        t9.classes(result) == ["cleared_but_present"] and bool(w.k.jobs) and not t9.deletes(w),
    )
    # The per-attempt authority guard still decides: a re-adoption after the first read keeps
    # the Job (the guard re-reads before the delete).
    w, lease, name = distinct_world()
    w.leases.find = t9.superseded_after_first_read(w.leases.find)
    result = sweep(w, sweeper)
    pin(
        "S5",
        f"re-adopted between the read and the delete: refused, nothing deleted ({result})",
        bool(w.k.jobs)
        and not t9.deletes(w)
        and w.store.rows[f"{ORG}/{name}/{lease}"].state == vt.RECONCILIATION_REQUIRED,
    )
    # Not listed: the list_open re-drive clears the distinct record without a delete.
    w, lease, name = distinct_world(job_listed=False)
    result = sweep(w, sweeper)
    pin(
        "S6",
        f"the Job gone: the open distinct record is re-driven to CLEARED, no delete ({result})",
        w.store.rows[f"{ORG}/{name}/{lease}"].state == vt.CLEARED
        and not t9.deletes(w)
        and "orphan_cleared" in t9.classes(result),
    )
    # A distinct record of another project of the same organization is not this scope's.
    w, lease, name = distinct_world()
    key = f"{ORG}/{name}/{lease}"
    w.store.rows[key] = dataclasses.replace(
        w.store.rows[key], project_id="99999999-9999-4999-8999-999999999999"
    )
    result = sweep(w, sweeper)
    pin(
        "S6b",
        f"a distinct record of another project: cleared_but_present, nothing deleted ({result})",
        t9.classes(result) == ["cleared_but_present"] and bool(w.k.jobs) and not t9.deletes(w),
    )
    # A Job whose name is not a valid key part is never looked up under it.
    w, lease, name = distinct_world()
    p = t4.provider(w.k)
    real_inventory = p.sweep_inventory_now

    def renamed() -> Any:
        found = real_inventory()
        return dataclasses.replace(
            found, jobs=tuple(dataclasses.replace(j, job_name=None) for j in found.jobs)
        )

    p.sweep_inventory_now = renamed
    result = sweep(w, sweeper, provider=p)
    pin(
        "S7",
        "with no Job name the distinct key is never read: cleared_but_present, no delete",
        t9.classes(result) == ["cleared_but_present"] and bool(w.k.jobs),
    )
    return flags


def section_s_inventory() -> None:
    w, lease, name = distinct_world()
    found = t4.provider(w.k).sweep_inventory_now()
    check(
        "S8",
        f"the inventory carries a signed Job's name ({found})",
        [(j.lease_id, j.job_name, j.signed) for j in found.jobs] == [(lease, name, True)],
    )
    p = t4.provider(w.k)
    p._identity_key = bytes(range(1, 33))
    found = p.sweep_inventory_now()
    check(
        "S9",
        "an unsigned Job carries no name (it is never a key part)",
        [(j.job_name, j.signed) for j in found.jobs] == [(None, False)],
    )
    w.k.jobs[name]["metadata"]["name"] = "Not_A_DNS_Name"
    found = t4.provider(w.k).sweep_inventory_now()
    check(
        "S10",
        "a name that is not a DNS-1123 label is dropped",
        [j.job_name for j in found.jobs] == [None],
    )


# --- U: the unknown-scope scan with another context blocked -------------------------------------


def unknown_world() -> tuple[Any, str]:
    w = t9.cluster_world()
    mine = t9.job(w)
    w.leases.rows[mine.lease_record_id] = dataclasses.replace(
        w.leases.rows[mine.lease_record_id], scope_digest="e" * 64
    )
    t9.gone(w, mine)
    return w, mine.lease_id


def section_u(sweeper: Any = sw) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if sweeper is sw and bk is REAL_BK:
            check(tag, description, condition)

    def clusters(w: Any, *targets: Any) -> Any:
        return asyncio.run(
            sweeper.sweep_clusters(
                tuple(targets),
                request_id="sweep-req-u",
                leases_for=lambda org: w.leases,
                store_for=lambda org, live: w.store,
                adapt=vt.adapt_byoc_provider,
                alerts=w.alerts,
                termination_alerts=w.termination_alerts,
                sleep=t9._no_sleep,
                now=lambda: t9.NOW,
            )
        )

    def blocked_cluster() -> Any:
        k = t9.ClusterK8s()
        k.fail["namespaces"] = t4.R(1, "", "The connection to the server was refused")
        return k

    w, lease = unknown_world()
    result = clusters(
        w, t9.Target(w.k, orgs=(ORG,)), t9.Target(blocked_cluster(), orgs=(t4.OTHER_ORG,))
    )
    pin(
        "U1",
        f"another organization's context blocked: ORG's unknown-scope lease still alerted "
        f"({result.unknown_scope_leases}, {result.alerts})",
        result.unknown_scope_leases == (lease,)
        and "lease_scope_unknown" in result.alerts
        and "cluster_unreachable" in result.alerts
        and result.blocked_clusters == 1
        and result.to_dict()["status"] == "BLOCKED"
        and result.needs_attention,
    )
    w, lease = unknown_world()
    result = clusters(w, t9.Target(w.k, orgs=(ORG,)), t9.Target(t9.attacker(), orgs=()))
    pin(
        "U2",
        f"an unbound context: the bound organization's scan still runs ({result.alerts})",
        result.unknown_scope_leases == (lease,)
        and "context_not_bound" in result.alerts
        and result.blocked_clusters == 1,
    )
    w, lease = unknown_world()
    result = clusters(
        w, t9.Target(w.k, orgs=(ORG,)), t9.Target(blocked_cluster(), orgs=(ORG, t4.OTHER_ORG))
    )
    pin(
        "U3",
        "an organization bound to the blocked context: none of its leases is called unknown",
        not result.unknown_scope_leases
        and "lease_scope_unknown" not in result.alerts
        and result.blocked_clusters == 1,
    )
    w, lease = unknown_world()
    result = clusters(w, t9.Target(w.k, orgs=(ORG,)))
    pin(
        "U4",
        "nothing blocked: as before, alerted and the pass SWEPT",
        result.unknown_scope_leases == (lease,) and result.blocked_clusters == 0,
    )
    return flags


def section_u_cli() -> None:
    """Through the real CLI: exit 3, BLOCKED, and the bound organization's scan alerted."""
    saved = {n: getattr(t9.worker, n) for n in t9.CLI_SAVED}
    try:
        w, lease = unknown_world()
        blocked = t9.ClusterK8s()
        blocked.fail["namespaces"] = t4.R(1, "", "The connection to the server was refused")
        rc, lines, events, *_ = t9.run_sweep_cli(
            w.k,
            "--bind",
            f"victim={ORG}",
            "--bind",
            f"down={t4.OTHER_ORG}",
            contexts=("victim", "down"),
            bind=None,
            by_context={"victim": w.k, "down": blocked},
        )
        codes = [e.get("code") for e in events if e.get("event") == "sweeper_alert"]
        check(
            "U5",
            f"CLI: exit 3, BLOCKED, lease_scope_unknown alerted for the read organization "
            f"({rc}, {codes})",
            rc == 3
            and lines[0]["status"] == "BLOCKED"
            and lines[0]["unknown_scope_leases"] == [lease]
            and "lease_scope_unknown" in codes,
        )
    finally:
        for n, v in saved.items():
            setattr(t9.worker, n, v)


# --- C: the provision CLI wires the store --------------------------------------------------------


def section_c() -> None:
    worker = worker_main
    assert t4.worker is worker_main
    saved_store = worker.RECONCILIATION_STORE
    saved_factory = worker.KUBECTL_FACTORY
    defaults = bk.BYOCKubernetesProvider.__init__.__kwdefaults__
    saved_admit = defaults["admit"]
    defaults["admit"] = t4.Admit()
    try:
        k = drifting()
        store = FencedStore()
        built: list[tuple] = []

        def records(environ: Any, org: Any, scope: str) -> Any:
            built.append((str(org), scope))
            return store

        worker.RECONCILIATION_STORE = records
        rc, line, _err = t4.run_cli(t4.submit_argv(), k)
        lease = lease_of(k)
        check(
            "C1",
            f"CLI submit: exit 3, termination_unverified naming the record, the store built for "
            f"the tenant and the lease's scope ({rc}, {line.get('detail')}, {built})",
            rc == 3
            and line.get("code") == "termination_unverified"
            and line.get("evidence", {}).get("reconciliation_record")
            == {
                "key": f"{ORG}/{lease}/{lease}",
                "state": vt.RECONCILIATION_REQUIRED,
                "path": "template_drift",
            }
            and built == [(ORG, lease_scope(k, lease))]
            and [r.state for r in store.rows.values()] == [vt.RECONCILIATION_REQUIRED],
        )

        def no_database(environ: Any, org: Any, scope: str) -> Any:
            raise ValueError("SOVRA_DATABASE_URL is not set")

        worker.RECONCILIATION_STORE = no_database
        k = drifting()
        rc, line, _err = t4.run_cli(t4.submit_argv(), k)
        check(
            "C2",
            f"CLI submit with no database: record_unwritten, exit 3 ({line.get('detail')})",
            rc == 3
            and line.get("code") == "termination_unverified"
            and line.get("evidence", {}).get("reconciliation_record")
            == {"state": "unwritten", "reason": "ValueError", "path": "template_drift"},
        )
        built.clear()
        worker.RECONCILIATION_STORE = records
        k = t4.FakeK8s()
        rc, line, _err = t4.run_cli(t4.submit_argv(), k)
        check(
            "C3",
            f"a successful CLI submit builds no record store ({rc}, {built})",
            rc == 0 and not built,
        )
    finally:
        worker.RECONCILIATION_STORE = saved_store
        worker.KUBECTL_FACTORY = saved_factory
        defaults["admit"] = saved_admit


# --- M: each pin RED on its mutant ---------------------------------------------------------------


def _mutant(path: str, name: str, old: str, new: str) -> Any:
    source = (ROOT / path).read_text()
    assert source.count(old) == 1, old
    spec = importlib.util.spec_from_loader(name, loader=None)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    exec(compile(source.replace(old, new), name, "exec"), mod.__dict__)
    return mod


def section_m() -> None:
    with warnings.catch_warnings():
        # A mutant that drives the store inside a running loop leaves a coroutine un-awaited.
        warnings.simplefilter("ignore", RuntimeWarning)
        _section_m()


def _section_m() -> None:
    global bk
    provider_path = "workers/training/byoc_kubernetes_provider.py"
    sweeper_path = "workers/training/orphan_resource_sweeper.py"
    provider_mutants = (
        (
            "M1 a path not recorded (read-back)",
            '                detail = f"the created job could not be read back ({exc}); cleanup: '
            '{cleanup}"\n                return self._record_unverified(name, lease_id, held, '
            'detail, "read_back")',
            '                detail = f"the created job could not be read back ({exc}); cleanup: '
            '{cleanup}"\n                return _blocked("provision", '
            '"termination_unverified", detail)',
        ),
        (
            "M2 a CLEARED record rewritten",
            "        if prior is not None and prior.state == CLEARED:\n            key, job_id",
            "        if False:\n            key, job_id",
        ),
        (
            "M3 a third key",
            "            if prior is not None and prior.state == CLEARED:\n                raise",
            "            if False:\n                raise",
        ),
        (
            "M4 a new request id for an open record",
            'request_id=f"provision-{uuid.uuid4()}" if prior is None else prior.request_id,',
            'request_id=f"provision-{uuid.uuid4()}",',
        ),
        (
            "M5 the running-loop refusal removed",
            "    try:\n        asyncio.get_running_loop()\n    except RuntimeError:\n"
            "        return asyncio.run(call())\n    raise _RecordUnwritten(",
            "    return asyncio.run(call())\n    raise _RecordUnwritten(",
        ),
        (
            "M6 no alert",
            "        self._alert_unverified(\n            record.job_id,",
            "        (lambda *a, **k: None)(\n            record.job_id,",
        ),
        (
            "M7b the wrong path named in the evidence",
            'return self._record_unverified(name, lease_id, held, detail, "template_drift")',
            'return self._record_unverified(name, lease_id, held, detail, "read_back")',
        ),
        (
            "M7c the result's code changed for a recorded cleanup",
            '            "termination_unverified",\n            f"reconciliation record open; ',
            '            "job_state_unknown",\n            f"reconciliation record open; ',
        ),
        (
            "M7 the inventory drops the name",
            "                    job_name=(\n                        job_name\n",
            "                    job_name=(\n                        None\n",
        ),
    )
    for tag, old, new in provider_mutants:
        mutant = _mutant(provider_path, "provider_mutant_f2", old, new)
        saved = bk
        sys.modules["workers.training.byoc_kubernetes_provider"] = mutant
        bk = mutant
        t4.bk = mutant
        t9.bk = mutant
        try:
            flags = section_p(module=mutant) + section_s(record=False)
        except Exception:  # noqa: BLE001 -- a mutant that crashes is red
            flags = [False]
        finally:
            bk = saved
            t4.bk = saved
            t9.bk = saved
            sys.modules["workers.training.byoc_kubernetes_provider"] = saved
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))
    sweeper_mutants = (
        (
            "M8 the distinct record ignored",
            "        if job_name is not None and await _distinct_open(",
            "        if False and await _distinct_open(",
        ),
        (
            "M9 the distinct key reused without its guard",
            "                cleared,\n                port,\n                store,\n",
            "                cleared,\n                getattr(port, '_port', port),\n"
            "                store,\n",
        ),
        (
            "M10b the distinct record's project not checked",
            "        and (record.project_id, record.provider) == (scope.project_id, PROVIDER)\n",
            "        and record.provider == PROVIDER\n",
        ),
        (
            "M10 a cleared distinct record treated as open",
            "        and record.state != vt.CLEARED\n",
            "",
        ),
        (
            "M11 an unreadable distinct record treated as open",
            "    except Exception:  # noqa: BLE001\n        return False\n    return (\n",
            "    except Exception:  # noqa: BLE001\n        return True\n    return (\n",
        ),
        (
            "M12 the scan silenced by any blocked context",
            "        if leases is None or unread_orgs.issuperset((org,)):",
            "        if leases is None or blocked:",
        ),
        (
            "M13 the scan ignores the blocked context's organizations",
            "            unread_orgs |= allowed\n",
            "",
        ),
    )
    for tag, old, new in sweeper_mutants:
        mutant = _mutant(sweeper_path, "sweeper_mutant_f2", old, new)
        try:
            flags = section_s(sweeper=mutant) + section_u(sweeper=mutant)
        except Exception:  # noqa: BLE001
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))


def main() -> None:
    section_p()
    section_s()
    section_s_inventory()
    section_u()
    section_u_cli()
    section_c()
    section_m()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} of {CHECKS[0]} checks failed")
        raise SystemExit(1)
    print(f"{CID}: {CHECKS[0]}/{CHECKS[0]} checks pass")


if __name__ == "__main__":
    main()
