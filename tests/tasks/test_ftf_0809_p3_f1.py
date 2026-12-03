#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0809-P3-F1 -- an unfinished local record is never stranded (certifier return of
FTF-0809-P3; Control-plane ruling 2026-12-03).

The defect: a pass killed between FTF-0808's intent write and its CLEARED write (by the P3 overrun
alarm, a crash, SIGKILL of the service, or an operator CLI dying) left the record TERMINATING with
the lease released. The local sweep only worked leases still on the claim list, so every later
pass was SWEPT, needed no attention and raised nothing, forever.

workers/training/orphan_resource_sweeper.py (`_sweep_local_org`, `_local_lease_row`):
  R  every local pass re-drives this organization's open local_nvidia records (TERMINATING and
     RECONCILIATION_REQUIRED, `list_open`, the local scope) through terminate_and_verify, with the
     holder and fencing epoch read from the record's lease. A released lease reads back absent and
     the record clears (`record_cleared`); one that cannot be cleared is alerted and the pass needs
     attention. Records the pass already worked, another organization's and another provider's
     are not re-driven; an unreadable record list makes the pass BLOCKED.
  K  the kill, forced at both points: (1) after the intent write and (2) after the release, before
     CLEARED. The next pass clears it, or alerts and needs attention when it cannot.
workers/training/__main__.py (`device-lease sweep`):
  A  the overrun alarm now has a handler: it writes ONE prepared content-free `sweeper_alert`
     (`pass_overrun`) to stderr and ends the process (exit 3); it leaves no partial liveness file
     (a real subprocess whose pass hangs). The CLI wires the tenant's lease store for the re-drive.
  M  each pin RED on its mutant (the re-drive removed is the certifier's repro).

Postgres (as sovra_app, through the real CLI): tests/integration/test_ftf_0809_p2_unbeaten.py "F1:".

Run: `uv run python3 tests/tasks/test_ftf_0809_p3_f1.py`
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import types
import uuid
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.__main__ as worker  # noqa: E402
import workers.training.orphan_resource_sweeper as sw  # noqa: E402
import workers.training.verified_termination as vt  # noqa: E402
from packages.security.content_free_telemetry import emit_event  # noqa: E402
from workers.training.local_nvidia_provider import (  # noqa: E402
    COMPUTE_APPS_QUERY,
    LeaseStoreRefused,
)

CID = "FTF-0809-P3-F1"
CHECKS = [0]
FAILURES: list[str] = []
REAL_SW = sw
ORG = "11111111-1111-4111-8111-111111111111"
OTHER = "33333333-3333-4333-8333-333333333333"


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


class Killed(BaseException):
    """The process dying mid-pass (SIGALRM's default action, SIGKILL, a crash): nothing after it
    runs in that pass, nothing catches it."""


class Store:
    """FTF-0808's ReconciliationStore with `list_open`, in memory; `kill_on` kills the pass at the
    first write of that state."""

    def __init__(self) -> None:
        self.rows: dict[str, vt.ReconciliationRecord] = {}
        self.seen: set[str] = set()
        self.kill_on: str | None = None
        self.fail_list = False

    async def read(self, key: str) -> vt.ReconciliationRecord | None:
        self.seen.add(key)
        return self.rows.get(key)

    async def write(self, record: vt.ReconciliationRecord) -> None:
        if self.kill_on is not None and record.state == self.kill_on:
            self.kill_on = None
            raise Killed()
        # As SqlReconciliationStore: a stored key is updated only by a store that read it first
        # (the generation fence); a blind write of an existing record is refused.
        if record.key in self.rows and record.key not in self.seen:
            raise RuntimeError("stale record: written without a read")
        self.rows[record.key] = record

    async def list_open(self, provider: str) -> list[vt.ReconciliationRecord]:
        if self.fail_list:
            raise RuntimeError("store down")
        return [r for r in self.rows.values() if r.provider == provider and r.state != vt.CLEARED]


class Leases:
    """The lease store the re-drive reads (holder and epoch) and the port releases."""

    def __init__(self) -> None:
        self.rows: dict[str, Any] = {}
        self.fail: str | None = None

    def add(self, lease_id: str, holder: str, epoch: int, state: str = "active") -> None:
        self.rows[lease_id] = types.SimpleNamespace(
            lease_id=lease_id, holder_ref=holder, fencing_epoch=epoch, state=state
        )

    def get(self, lease_id: uuid.UUID) -> Any:
        if self.fail == "down":
            raise RuntimeError("lease store down")
        row = self.rows.get(str(lease_id))
        if row is None or self.fail == "missing":
            raise LeaseStoreRefused("lease_not_found")
        return row


class Port:
    """FTF-0808's local port over the lease store, as FTF-0802-F1 makes it: terminate is bound to
    a holder and epoch; a released lease is a replay (TERMINATED, released); the inventory reads
    the lease's state."""

    def __init__(
        self, leases: Leases, refuse: bool = False, kill_after_release: bool = False
    ) -> None:
        self.leases = leases
        self.refuse = refuse
        self.kill_after_release = kill_after_release
        self.terminated: list[str] = []
        self.holder: str | None = None
        self.epoch: int | None = None

    def bound(self, request: vt.TerminationRequest) -> Port:
        bound = Port(self.leases, self.refuse, self.kill_after_release)
        bound.terminated = self.terminated
        bound.holder, bound.epoch = request.holder_ref, request.fencing_epoch
        return bound

    async def terminate(self, lease_id: str) -> vt.TerminationOutcome:
        self.terminated.append(lease_id)
        row = self.leases.rows[lease_id]
        if self.refuse or (row.holder_ref, row.fencing_epoch) != (self.holder, self.epoch):
            return vt.TerminationOutcome(kind=vt.OutcomeKind.REFUSED, code="lease_holder_mismatch")
        row.state = "released"
        return vt.TerminationOutcome(kind=vt.OutcomeKind.TERMINATED, verified=True)

    async def inventory(self, lease_id: str) -> vt.Inventory:
        row = self.leases.rows[lease_id]
        kind = vt.InventoryKind.ABSENT if row.state == "released" else vt.InventoryKind.PRESENT
        return vt.Inventory(kind=kind, holder_ref=row.holder_ref)


class Claims:
    """The P2 claim store: `claimed` lists the claimed leases still ACTIVE (as the real one)."""

    def __init__(self, leases: Leases, unbeaten: tuple[str, ...] = ()) -> None:
        self.leases = leases
        self.unbeaten_ids = list(unbeaten)
        self.claimed: list[str] = []

    def unbeaten(self, provider: str) -> list[str]:
        return [x for x in self.unbeaten_ids if x not in self.claimed]

    def claim_unbeaten(self, lease_id: uuid.UUID, provider: str) -> Any:
        self.claimed.append(str(lease_id))
        return None

    def claimed_unbeaten(self, provider: str) -> list[Any]:
        out = []
        for x in self.claimed:
            row = self.leases.rows[x]
            if row.state == "active":
                out.append(
                    types.SimpleNamespace(
                        lease_id=x, holder_ref=row.holder_ref, fencing_epoch=row.fencing_epoch
                    )
                )
        return out


class Alerts:
    def __init__(self) -> None:
        self.raised: list[Any] = []

    async def raise_alert(self, alert: Any) -> None:
        self.raised.append(alert)


async def _no_sleep(_s: float) -> None:
    return None


def run_pass(
    module: Any,
    store: Store,
    leases: Leases,
    claims: Claims,
    port: Port,
    orgs: tuple[str, ...] = (ORG,),
    leases_for: Any = "default",
) -> tuple[Any, Alerts, Alerts]:
    alerts, term_alerts = Alerts(), Alerts()
    store.seen.clear()  # each pass builds its own store: no generation seen yet
    kw: dict[str, Any] = {}
    if leases_for == "default":
        kw["leases_for"] = lambda org: leases
    elif leases_for is not None:
        kw["leases_for"] = leases_for
    result = asyncio.run(
        module.sweep_local(
            orgs,
            request_id="sweep-f1",
            claims_for=lambda org: claims,
            port_for=lambda org: port,
            store_for=lambda org: store,
            alerts=alerts,
            termination_alerts=term_alerts,
            sleep=_no_sleep,
            max_attempts=1,
            **kw,
        )
    )
    return result, alerts, term_alerts


def findings(result: Any, org: str = ORG) -> dict[str, tuple[str, str]]:
    for o, r in result.organizations:
        if o == org:
            return {f.lease_id: (f.classification, f.code) for f in r.findings}
    return {}


def record(
    lease: str, org: str = ORG, state: str = vt.TERMINATING, provider: str = "local_nvidia"
) -> vt.ReconciliationRecord:
    return vt.ReconciliationRecord(
        key=f"{org}/{lease}/{lease}",
        organization_id=org,
        project_id="unbound",
        job_id=lease,
        lease_id=lease,
        provider=provider,
        state=state,
        attempts=0 if state == vt.TERMINATING else 1,
        last_code="intent" if state == vt.TERMINATING else "attempts_exhausted",
        pending_charges_open=True,
        request_id="req-crashed",
    )


def lease_id(n: int) -> str:
    return f"7d3c1e2a-0809-4003-8f10-{n:012d}"


# --- K and R: the kill and the re-drive -----------------------------------------------------------


def section_kr(module: Any = sw) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is REAL_SW:
            check(tag, description, condition)

    # (1) Killed after the intent write: TERMINATING, the lease still active and claimed.
    lease = lease_id(1)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-1", 41)
    claims = Claims(leases, unbeaten=(lease,))
    store.kill_on = vt.TERMINATING
    try:
        run_pass(module, store, leases, claims, Port(leases))
        killed = False
    except Killed:
        killed = True
    pin(
        "K1",
        "the kill after the intent write leaves nothing but the (absent) intent; the lease active",
        killed and leases.rows[lease].state == "active",
    )
    result, alerts, _ = run_pass(module, store, leases, claims, Port(leases))
    pin(
        "K1b",
        f"...the next pass clears it ({findings(result)})",
        findings(result).get(lease, ("",))[0] in ("unbeaten_cleared", "record_cleared")
        and store.rows[f"{ORG}/{lease}/{lease}"].state == vt.CLEARED
        and leases.rows[lease].state == "released",
    )
    # (2) Killed after the release, before CLEARED: TERMINATING, the lease released (the claim
    # list no longer shows it) -- the certifier's repro.
    lease = lease_id(2)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-2", 42)
    claims = Claims(leases, unbeaten=(lease,))
    store.kill_on = vt.CLEARED
    try:
        run_pass(module, store, leases, claims, Port(leases))
        killed = False
    except Killed:
        killed = True
    key = f"{ORG}/{lease}/{lease}"
    pin(
        "K2",
        "the kill after the release leaves TERMINATING with the lease released",
        killed
        and store.rows[key].state == vt.TERMINATING
        and leases.rows[lease].state == "released",
    )
    result, alerts, _ = run_pass(module, store, leases, claims, Port(leases))
    pin(
        "K2b",
        f"...the next pass re-drives it to CLEARED, the charge closed ({findings(result)})",
        findings(result).get(lease) == ("record_cleared", "cleared")
        and store.rows[key].state == vt.CLEARED
        and not store.rows[key].pending_charges_open
        and not result.needs_attention,
    )
    result, alerts, _ = run_pass(module, store, leases, claims, Port(leases))
    pin("K2c", "...and the pass after finds nothing left to re-drive", findings(result) == {})
    # An earlier RECONCILIATION_REQUIRED of a released lease is re-driven too.
    lease = lease_id(3)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-3", 43, state="released")
    store.rows[f"{ORG}/{lease}/{lease}"] = record(lease, state=vt.RECONCILIATION_REQUIRED)
    result, _, _ = run_pass(module, store, leases, Claims(leases), Port(leases))
    pin(
        "R1",
        "an earlier RECONCILIATION_REQUIRED record of a released lease is cleared",
        findings(result).get(lease, ("",))[0] == "record_cleared"
        and store.rows[f"{ORG}/{lease}/{lease}"].state == vt.CLEARED,
    )
    # The re-drive is bound to the lease's holder and epoch (FTF-0802-F1).
    lease = lease_id(4)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-4", 44, state="active")
    store.rows[f"{ORG}/{lease}/{lease}"] = record(lease)
    port = Port(leases)
    result, _, _ = run_pass(module, store, leases, Claims(leases), port)
    pin(
        "R2",
        "the re-drive terminates under the lease's own holder and fencing epoch",
        port.terminated == [lease] and findings(result).get(lease, ("",))[0] == "record_cleared",
    )
    # Cannot be cleared: no holder to bind the terminate to (the lease row is gone, unreadable,
    # or another organization's, which the tenant-scoped store reports as not found). Alerted
    # orphan_termination_refused every pass, needs attention, never terminated, never cleared.
    for why, setup, code in (
        ("the lease is not in the store", "missing", "lease_record_missing"),
        ("the lease store fails", "down", "lease_store_unavailable"),
    ):
        lease = lease_id(5)
        store, leases = Store(), Leases()
        leases.add(lease, "holder-5", 45, state="released")
        key = f"{ORG}/{lease}/{lease}"
        store.rows[key] = before = record(lease)
        leases.fail = setup
        port = Port(leases)
        ok = True
        for _ in range(2):
            result, alerts, _ = run_pass(module, store, leases, Claims(leases), port)
            ok = ok and (
                [(a.code, a.lease_id) for a in alerts.raised]
                == [("orphan_termination_refused", lease)]
                and findings(result).get(lease) == ("orphan_unresolved", code)
                and result.needs_attention
            )
        pin(
            f"R3 {why}",
            f"{why}: orphan_termination_refused on every pass, needs attention, not terminated, the record unchanged",
            ok and port.terminated == [] and store.rows[key] == before,
        )
    lease = lease_id(6)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-6", 46, state="released")
    store.rows[f"{ORG}/{lease}/{lease}"] = record(lease)
    result, alerts, _ = run_pass(
        module, store, leases, Claims(leases), Port(leases), leases_for=None
    )
    pin(
        "R3b",
        "no lease store wired: the same (lease_store_unavailable), never cleared",
        [a.code for a in alerts.raised] == ["orphan_termination_refused"]
        and findings(result).get(lease) == ("orphan_unresolved", "lease_store_unavailable")
        and result.needs_attention
        and store.rows[f"{ORG}/{lease}/{lease}"].state == vt.TERMINATING,
    )
    result, alerts, _ = run_pass(
        module,
        store,
        leases,
        Claims(leases),
        Port(leases),
        leases_for=lambda o: (_ for _ in ()).throw(RuntimeError("x")),
    )
    pin(
        "R3c",
        "a lease store that cannot be built: the same",
        findings(result).get(lease) == ("orphan_unresolved", "lease_store_unavailable")
        and result.needs_attention,
    )
    for why, holder, epoch in (
        ("no holder", None, 46),
        ("an epoch that is not an int", "holder-6", "46"),
        ("a bool epoch", "holder-6", True),
    ):
        store, leases = Store(), Leases()
        leases.add(lease, "holder-6", 46, state="released")
        leases.rows[lease].holder_ref, leases.rows[lease].fencing_epoch = holder, epoch
        store.rows[f"{ORG}/{lease}/{lease}"] = record(lease)
        port = Port(leases)
        result, alerts, _ = run_pass(module, store, leases, Claims(leases), port)
        pin(
            f"R3d {why}",
            f"a lease row with {why}: lease_store_unavailable, refused, nothing terminated",
            findings(result).get(lease) == ("orphan_unresolved", "lease_store_unavailable")
            and [a.code for a in alerts.raised] == ["orphan_termination_refused"]
            and port.terminated == []
            and store.rows[f"{ORG}/{lease}/{lease}"].state == vt.TERMINATING,
        )
    # No reconciliation store: BLOCKED before anything is claimed or terminated.
    lease = lease_id(15)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-15", 55)
    claims = Claims(leases, unbeaten=(lease,))
    port = Port(leases)
    alerts, term_alerts = Alerts(), Alerts()
    result = asyncio.run(
        module.sweep_local(
            (ORG,),
            request_id="sweep-f1",
            claims_for=lambda org: claims,
            port_for=lambda org: port,
            store_for=lambda org: None,
            alerts=alerts,
            termination_alerts=term_alerts,
            sleep=_no_sleep,
            max_attempts=1,
            leases_for=lambda org: leases,
        )
    )
    pin(
        "R3e",
        "no reconciliation store: BLOCKED reconciliation_store_unavailable, one alert, nothing "
        "claimed or terminated",
        result.organizations[0][1].status == "BLOCKED"
        and [a.code for a in alerts.raised] == ["reconciliation_store_unavailable"]
        and claims.claimed == []
        and port.terminated == [],
    )
    # An attempt that cannot verify writes nothing: the earlier record keeps its request id, code
    # and attempt count (TERMINATING and RECONCILIATION_REQUIRED alike).
    for tag, state in (("R4", vt.TERMINATING), ("R4a", vt.RECONCILIATION_REQUIRED)):
        lease = lease_id(7)
        store, leases = Store(), Leases()
        leases.add(lease, "holder-7", 47, state="active")
        key = f"{ORG}/{lease}/{lease}"
        prior = record(lease, state=state)
        if state == vt.RECONCILIATION_REQUIRED:
            prior = dataclasses.replace(prior, attempts=3)
        store.rows[key] = prior
        port = Port(leases, refuse=True)
        result, alerts, term = run_pass(module, store, leases, Claims(leases), port)
        line = result.organizations[0][1].terminations
        pin(
            tag,
            f"a {state} re-drive that cannot verify: alerted, needs attention, the record exactly as it was ({store.rows[key]})",
            port.terminated == [lease]
            and [a.code for a in term.raised] == ["termination_refused"]
            and findings(result).get(lease) == ("orphan_unresolved", "termination_refused")
            and result.needs_attention
            and store.rows[key] == prior
            and len(line) == 1
            and line[0]["record"] == prior.to_dict(),
        )
    lease = lease_id(14)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-14", 54, state="released")
    key = f"{ORG}/{lease}/{lease}"
    store.rows[key] = dataclasses.replace(
        record(lease, state=vt.RECONCILIATION_REQUIRED), attempts=4
    )
    result, _, _ = run_pass(module, store, leases, Claims(leases), Port(leases))
    pin(
        "R4c",
        "...and a RECONCILIATION_REQUIRED re-drive that verifies clears it (the charge closed)",
        findings(result).get(lease, ("",))[0] == "record_cleared"
        and store.rows[key].state == vt.CLEARED
        and not store.rows[key].pending_charges_open,
    )
    lease = lease_id(13)
    store, leases = Store(), Leases()
    leases.add(lease, "", 53, state="active")
    store.rows[f"{ORG}/{lease}/{lease}"] = record(lease)
    port = Port(leases)
    result, alerts, _ = run_pass(module, store, leases, Claims(leases), port)
    pin(
        "R4b",
        "a re-drive refused as invalid (an empty holder): orphan_termination_refused, needs attention, nothing terminated",
        [a.code for a in alerts.raised] == ["orphan_termination_refused"]
        and findings(result).get(lease) == ("orphan_unresolved", "invalid_request")
        and result.needs_attention
        and port.terminated == []
        and store.rows[f"{ORG}/{lease}/{lease}"].state == vt.TERMINATING,
    )
    # Scope: another organization's or provider's record, and records this pass already worked.
    lease, other_lease, byoc = lease_id(8), lease_id(9), lease_id(10)
    store, leases = Store(), Leases()
    for x in (lease, other_lease, byoc):
        leases.add(x, f"holder-{x[-2:]}", 48, state="released")
    store.rows["other"] = record(other_lease, org=OTHER)
    store.rows["byoc"] = record(byoc, provider="byoc_kubernetes")
    port = Port(leases)
    result, alerts, _ = run_pass(module, store, leases, Claims(leases), port)
    pin(
        "R5",
        "another organization's and another provider's records are not re-driven",
        port.terminated == []
        and findings(result) == {}
        and store.rows["other"].state == vt.TERMINATING,
    )
    lease = lease_id(11)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-11", 51)
    claims = Claims(leases, unbeaten=(lease,))
    port = Port(leases, refuse=True)
    result, _, _ = run_pass(module, store, leases, claims, port)
    pin(
        "R6",
        "a lease this pass already worked (claimed, refused) is not re-driven again in the same pass",
        port.terminated == [lease] and findings(result).get(lease, ("",))[0] == "orphan_unresolved",
    )
    store, leases = Store(), Leases()
    store.fail_list = True
    result, alerts, _ = run_pass(module, store, leases, Claims(leases), Port(leases))
    org_result = result.organizations[0][1]
    pin(
        "R7",
        "an unreadable record list: the pass is BLOCKED reconciliation_store_unavailable",
        org_result.status == "BLOCKED"
        and org_result.code == "reconciliation_store_unavailable"
        and [a.code for a in alerts.raised] == ["reconciliation_store_unavailable"],
    )
    lease = lease_id(12)
    store, leases = Store(), Leases()
    leases.add(lease, "holder-12", 52)
    claims = Claims(leases, unbeaten=(lease,))
    store.fail_list = True
    result, _, _ = run_pass(module, store, leases, claims, Port(leases))
    pin(
        "R7b",
        "...the terminations the pass already made are still reported",
        len(result.organizations[0][1].terminations) == 1,
    )
    for why, records in (("not a list", "x"), ("a non-record", ["x"])):
        store, leases = Store(), Leases()

        async def listed(provider: str, records: Any = records) -> Any:
            return records

        store.list_open = listed  # type: ignore[method-assign]
        result, _, _ = run_pass(module, store, leases, Claims(leases), Port(leases))
        pin(
            f"R8 {why}",
            f"a record list that is {why}: BLOCKED",
            result.organizations[0][1].status == "BLOCKED",
        )
    pin("R9", "record_cleared is a closed class of the sweep", "record_cleared" in module.CLASSES)
    return flags


# --- A: the overrun handler -----------------------------------------------------------------------


def section_a() -> None:
    line = worker._overrun_line("sweep-x")
    data = json.loads(line.decode())
    check(
        "A1",
        f"the prepared overrun alert is one content-free sweeper_alert line ({data})",
        line.endswith(b"\n")
        and line.count(b"\n") == 1
        and data
        == {
            "event": "sweeper_alert",
            "request_id": "sweep-x",
            "provider": "local_nvidia",
            "code": "pass_overrun",
        }
        and dict(
            emit_event("sweeper_alert", {k: v for k, v in data.items() if k != "event"}).fields
        )
        == {k: v for k, v in data.items() if k != "event"},
    )
    check("A2", "pass_overrun is a closed sweeper alert code", "pass_overrun" in sw.ALERT_CODES)
    script = textwrap.dedent(
        f"""
        import sys, time, types, uuid
        sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'apps' / 'api')!r}]
        import workers.training.__main__ as w
        w.PASS_DEADLINE_FACTOR = float(sys.argv[2])
        calls = {{"n": 0}}
        class Claims:
            def unbeaten(self, provider):
                calls["n"] += 1
                if calls["n"] >= int(sys.argv[3]):
                    time.sleep(30)
                return []
            def claimed_unbeaten(self, provider):
                return []
        class Store:
            async def read(self, key): return None
            async def write(self, record): pass
            async def list_open(self, provider): return []
        async def no_sleep(s): return None
        w.UNBEATEN_CLAIMS = lambda environ, org: Claims()
        w.RECONCILIATION_STORE = lambda environ, org, scope: Store()
        w.LEASE_STORE = lambda environ, org: types.SimpleNamespace(active_device_uuids=lambda: frozenset())
        w.SWEEP_SLEEP = no_sleep
        sys.exit(w.main(["device-lease", "sweep", "--organization-id", {ORG!r}, "--passes", "3", "--every", "10"],
                        env={{"SOVRA_SWEEP_LIVENESS_FILE": sys.argv[1], "PATH": ""}}))
        """
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "liveness.json")
        for tag, factor, hang_on, wrote_before in (
            ("A3", "0.1", "1", False),
            ("A4", "0.1", "2", True),
        ):
            if os.path.exists(path):
                os.unlink(path)
            done = subprocess.run(
                [sys.executable, "-c", script, path, factor, hang_on],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            lines = [json.loads(x) for x in done.stderr.splitlines() if x.startswith("{")]
            overruns = [x for x in lines if x.get("code") == "pass_overrun"]
            leftovers = sorted(os.listdir(tmp))
            content = Path(path).read_text(encoding="utf-8") if os.path.exists(path) else None
            if wrote_before:
                ok_file = (
                    content is not None
                    and json.loads(content)["status"] == "SWEPT"
                    and leftovers == ["liveness.json"]
                )
            else:
                ok_file = content is None and leftovers == []
            check(
                tag,
                f"a pass that hangs (pass {hang_on}) is ended by the alarm: exit 3, exactly one "
                f"pass_overrun alert, no partial liveness file ({done.returncode}, {overruns}, {leftovers})",
                done.returncode == 3 and len(overruns) == 1 and ok_file,
            )


# --- W: the CLI wires the tenant's lease store for the re-drive -----------------------------------


def section_w(module: Any = worker) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is worker:
            check(tag, description, condition)

    lease = lease_id(20)
    leases = Leases()
    leases.add(lease, "holder-20", 60, state="released")
    leases_b = Leases()
    lease_b = lease_id(21)
    leases_b.add(lease_b, "holder-21", 61, state="released")
    stores = {ORG: Store(), OTHER: Store()}
    key_a, key_b = f"{ORG}/{lease}/{lease}", f"{OTHER}/{lease_b}/{lease_b}"
    stores[ORG].rows[key_a] = record(lease)
    stores[OTHER].rows[key_b] = record(lease_b, org=OTHER)
    built: list[str] = []
    by_org = {ORG: leases, OTHER: leases_b}

    def lease_store(environ: Any, org: Any) -> Any:
        built.append(str(org))
        lz = by_org[str(org)]
        return types.SimpleNamespace(get=lz.get, active_device_uuids=lambda: frozenset())

    saved = {
        n: getattr(module, n)
        for n in (
            "UNBEATEN_CLAIMS",
            "LEASE_STORE",
            "RECONCILIATION_STORE",
            "SWEEP_SLEEP",
            "LocalNvidiaProvider",
        )
    }

    async def no_sleep(_s: float) -> None:
        return None

    class Provider:
        """The real provider replaced by one bound to the organization's lease double."""

        def __init__(self, **kw: Any) -> None:
            self.store = kw["lease_store"]

        async def terminate(self, lease_id: str, *, holder_ref: str, fencing_epoch: int) -> Any:
            row = self.store.get(uuid.UUID(lease_id))
            if (row.holder_ref, row.fencing_epoch) != (holder_ref, fencing_epoch):
                return types.SimpleNamespace(status="REFUSED", code="lease_holder_mismatch")
            return types.SimpleNamespace(status="TERMINATED", state="released")

        async def get_status(self, lease_id: str) -> Any:
            row = self.store.get(uuid.UUID(lease_id))
            return types.SimpleNamespace(
                status="STATUS", state=row.state, holder_ref=row.holder_ref
            )

    module.UNBEATEN_CLAIMS = lambda environ, org: Claims(by_org[str(org)])
    module.LEASE_STORE = lease_store
    module.RECONCILIATION_STORE = lambda environ, org, scope: stores[str(org)]
    module.SWEEP_SLEEP = no_sleep
    module.LocalNvidiaProvider = Provider
    out = io.StringIO()
    try:
        with redirect_stdout(out), warnings.catch_warnings():
            warnings.simplefilter("ignore")

            with redirect_stderr(io.StringIO()):
                rc = module.main(
                    [
                        "device-lease",
                        "sweep",
                        "--organization-id",
                        OTHER,
                        "--organization-id",
                        ORG,
                        "--passes",
                        "1",
                        "--every",
                        "10",
                    ],
                    env={"PATH": ""},
                )
    finally:
        for n, v in saved.items():
            setattr(module, n, v)
    pin(
        "W1",
        f"the CLI re-drives each organization's open record with its own lease store ({rc}, {built})",
        rc == 0
        and stores[ORG].rows[key_a].state == vt.CLEARED
        and stores[OTHER].rows[key_b].state == vt.CLEARED
        and {ORG, OTHER} <= set(built),
    )
    return flags


# --- G: one compute-process query; the pid never leaves the parser --------------------------------

GPU_X = "GPU-0809f1f1-0000-4000-8000-00000000f1f1"
PID = "987654321"


class ProbeHost:
    """A simulated host answering only the one compute-process query (owner rule 2026-12-02)."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Any, timeout: float) -> Any:
        from workers.training.nvidia_environment_validation import CommandResult

        self.calls.append(tuple(argv))
        if tuple(argv) == COMPUTE_APPS_QUERY:
            return CommandResult(0, self.answer, "")
        return CommandResult(9, "", "not simulated")


def section_g(module: Any = worker) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is worker:
            check(tag, description, condition)

    async def no_sleep(_s: float) -> None:
        return None

    def sweep(answer: str) -> tuple[int, str, str, str, ProbeHost]:
        host = ProbeHost(answer)
        saved = {
            n: getattr(module, n)
            for n in (
                "UNBEATEN_CLAIMS",
                "LEASE_STORE",
                "RECONCILIATION_STORE",
                "SWEEP_SLEEP",
                "RealHostAccess",
            )
        }
        leases = Leases()
        module.UNBEATEN_CLAIMS = lambda environ, org: Claims(leases)
        module.LEASE_STORE = lambda environ, org: types.SimpleNamespace(
            get=leases.get, active_device_uuids=lambda: frozenset()
        )
        module.RECONCILIATION_STORE = lambda environ, org, scope: Store()
        module.SWEEP_SLEEP = no_sleep
        module.RealHostAccess = lambda: host
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            live = os.path.join(tmp, "liveness.json")
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    rc = module.main(
                        [
                            "device-lease",
                            "sweep",
                            "--organization-id",
                            ORG,
                            "--passes",
                            "1",
                            "--every",
                            "10",
                        ],
                        env={"SOVRA_SWEEP_LIVENESS_FILE": live, "PATH": ""},
                    )
            finally:
                for n, v in saved.items():
                    setattr(module, n, v)
            content = Path(live).read_text(encoding="utf-8") if os.path.exists(live) else ""
        return rc, out.getvalue(), err.getvalue(), content, host

    rc, out, err, live, host = sweep(f"{GPU_X}, {PID}\n")
    alerts = [json.loads(x) for x in err.splitlines() if x.startswith("{")]
    alerts = [a for a in alerts if a.get("event") == "sweeper_alert"]
    pin(
        "G1",
        f"the sweeper asks the one compute-process query FTF-0802-F1 owns ({host.calls})",
        host.calls == [COMPUTE_APPS_QUERY],
    )
    pin(
        "G2",
        f"an unleased device is alerted by its UUID, and the pid appears in no alert, output line or liveness file ({rc}, {alerts})",
        [(a.get("code"), a.get("device_uuid")) for a in alerts]
        == [("unattributed_gpu_process", GPU_X)]
        and PID not in out + err + live
        and live != "",
    )
    rc, out, err, live, host = sweep(f"{GPU_X}\n")
    pin(
        "G3",
        f"an answer that is not `<device>, <pid>` stays BLOCKED inventory_unreadable ({rc})",
        rc == 3 and "inventory_unreadable" in err and '"BLOCKED"' in live,
    )
    return flags


def section_p() -> None:
    """The one compute-process parser (FTF-0802-F1's, shared): device UUIDs only."""
    from workers.training.local_nvidia_provider import compute_app_devices

    check(
        "P1",
        "each `<device>, <pid>` row gives its device, trimmed on both sides, the pid dropped",
        compute_app_devices(f"  {GPU_X} , {PID}\n\t{GPU_X}\t,7 \n \t\n\n") == (GPU_X, GPU_X),
    )
    check("P2", "no process: no device", compute_app_devices("") == ())
    check(
        "P3",
        "a row that is not exactly two fields: unreadable (None)",
        compute_app_devices(f"{GPU_X}\n") is None
        and compute_app_devices(f"{GPU_X}, 1, python\n") is None,
    )


# --- H: unresolved work makes the deployed sweeper unhealthy; an unattributed process does not ---


def section_h(sweeper: Any = sw, cli: Any = worker) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if sweeper is REAL_SW and cli is worker:
            check(tag, description, condition)

    now = 1_000_000.0
    for status, reason in (
        ("SWEPT", "healthy"),
        ("ATTENTION", "attention"),
        ("BLOCKED", "blocked"),
        ("WHATEVER", "unreadable"),
    ):
        text = json.dumps({"at": now - 5, "status": status})
        pin(
            f"H1 {status}",
            f"a liveness file saying {status} reads `{reason}`",
            sweeper.liveness_reason(text, now, 10) == reason
            and sweeper.liveness_healthy(text, now, 10) is (reason == "healthy"),
        )
    pin(
        "H1 stale",
        "an old SWEPT reads `stale`",
        sweeper.liveness_reason(json.dumps({"at": now - 31, "status": "SWEPT"}), now, 10)
        == "stale",
    )
    pin(
        "H1 bounds",
        "written this instant or exactly three intervals ago: healthy; in the future: stale",
        sweeper.liveness_reason(json.dumps({"at": now, "status": "SWEPT"}), now, 10) == "healthy"
        and sweeper.liveness_reason(json.dumps({"at": now - 30, "status": "SWEPT"}), now, 10)
        == "healthy"
        and sweeper.liveness_reason(json.dumps({"at": now + 1, "status": "SWEPT"}), now, 10)
        == "stale",
    )

    async def no_sleep(_s: float) -> None:
        return None

    def sweep(store: Store, leases: Leases, answer: str) -> tuple[int, dict[str, Any], str]:
        saved = {
            n: getattr(cli, n)
            for n in (
                "UNBEATEN_CLAIMS",
                "LEASE_STORE",
                "RECONCILIATION_STORE",
                "SWEEP_SLEEP",
                "RealHostAccess",
            )
        }
        cli.UNBEATEN_CLAIMS = lambda environ, org: Claims(leases)
        cli.LEASE_STORE = lambda environ, org: types.SimpleNamespace(
            get=leases.get, active_device_uuids=lambda: frozenset()
        )
        cli.RECONCILIATION_STORE = lambda environ, org, scope: store
        cli.SWEEP_SLEEP = no_sleep
        cli.RealHostAccess = lambda: ProbeHost(answer)
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            live = os.path.join(tmp, "liveness.json")
            try:
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    rc = cli.main(
                        [
                            "device-lease",
                            "sweep",
                            "--organization-id",
                            ORG,
                            "--passes",
                            "1",
                            "--every",
                            "10",
                        ],
                        env={"SOVRA_SWEEP_LIVENESS_FILE": live, "PATH": ""},
                    )
            finally:
                for n, v in saved.items():
                    setattr(cli, n, v)
            content = Path(live).read_text(encoding="utf-8") if os.path.exists(live) else "{}"
        lines = [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{")]
        passes = [x for x in lines if "gpu_processes" in x]
        return rc, (passes[-1] if passes else {}), json.loads(content).get("status", "")

    # Unresolved: a record with no holder to bind (its lease row is gone).
    lease = lease_id(30)
    store, leases = Store(), Leases()
    store.rows[f"{ORG}/{lease}/{lease}"] = record(lease)
    rc, line, live = sweep(store, leases, "")
    pin(
        "H2",
        f"a pass that leaves an orphan unresolved: liveness ATTENTION (unhealthy), the pass line "
        f"says health ATTENTION and needs_attention, exit 3 ({rc}, {line.get('health')}, {live})",
        live == "ATTENTION"
        and line.get("health") == "ATTENTION"
        and line.get("status") == "SWEPT"
        and line.get("needs_attention") is True
        and rc == 3,
    )
    # Information only: a compute process on a device no swept lease holds.
    rc, line, live = sweep(Store(), Leases(), f"{GPU_X}, {PID}\n")
    pin(
        "H3",
        f"an unattributed_gpu_process alert alone leaves the sweeper healthy (liveness SWEPT), "
        f"while the pass line still says needs_attention ({line.get('health')}, {live})",
        live == "SWEPT"
        and line.get("health") == "SWEPT"
        and line.get("needs_attention") is True
        and line.get("gpu_processes", {}).get("unattributed_devices") == 1,
    )
    rc, line, live = sweep(Store(), Leases(), "")
    pin(
        "H4",
        "a clean pass: SWEPT, healthy, needs_attention false, exit 0",
        live == "SWEPT" and line.get("needs_attention") is False and rc == 0,
    )
    store = Store()
    store.fail_list = True
    rc, line, live = sweep(store, Leases(), "")
    pin(
        "H5",
        f"a store that cannot be read: BLOCKED, never ATTENTION ({line.get('health')}, {live})",
        live == "BLOCKED" and line.get("health") == "BLOCKED",
    )
    return flags


def section_hc() -> None:
    """The container healthcheck prints its one content-free reason."""
    with tempfile.TemporaryDirectory() as tmp:
        live = os.path.join(tmp, "liveness.json")
        import time as _time

        for status, reason, code in (
            ("SWEPT", "healthy", 0),
            ("ATTENTION", "attention", 1),
            ("BLOCKED", "blocked", 1),
        ):
            Path(live).write_text(json.dumps({"at": _time.time(), "status": status}))
            done = subprocess.run(
                [sys.executable, str(ROOT / "infra/internal/factory/sweeper_health.py")],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env={
                    **os.environ,
                    "PYTHONPATH": f"{ROOT}:{ROOT / 'apps' / 'api'}",
                    "SOVRA_SWEEP_LIVENESS_FILE": live,
                    "SOVRA_SWEEP_EVERY_SECONDS": "10",
                },
            )
            check(
                f"H6 {status}",
                f"the healthcheck on {status}: exit {code}, prints `sweeper {reason}` "
                f"({done.returncode}, {done.stdout.strip()!r}, {done.stderr[-200:]!r})",
                done.returncode == code and done.stdout.strip() == f"sweeper {reason}",
            )
        done = subprocess.run(
            [sys.executable, str(ROOT / "infra/internal/factory/sweeper_health.py")],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={
                **os.environ,
                "PYTHONPATH": f"{ROOT}:{ROOT / 'apps' / 'api'}",
                "SOVRA_SWEEP_LIVENESS_FILE": os.path.join(tmp, "absent.json"),
            },
        )
        check(
            "H6 missing",
            "a missing liveness file: exit 1, `sweeper unreadable`",
            done.returncode == 1 and done.stdout.strip() == "sweeper unreadable",
        )


# --- M -----------------------------------------------------------------------------------------------


def _mutant(path: str, name: str, old: str, new: str) -> Any:
    source = (ROOT / path).read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    spec = importlib.util.spec_from_loader(name, loader=None)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    exec(compile(source.replace(old, new), name, "exec"), mod.__dict__)
    return mod


def section_m() -> None:
    path = "workers/training/orphan_resource_sweeper.py"
    for tag, old, new in (
        (
            "M1 no re-drive (the certifier's repro)",
            "    leases: LocalLeases | None = None\n    for record in open_records:\n",
            "    leases: LocalLeases | None = None\n    for record in []:\n",
        ),
        (
            "M2 the re-drive alerts nothing",
            '            await alert("orphan_termination_refused", lease_id)\n            findings.append(SweepFinding(lease_id, "orphan_unresolved", row))',
            '            findings.append(SweepFinding(lease_id, "orphan_unresolved", row))',
        ),
        (
            "M12 a lease without a holder terminated anyway",
            '            findings.append(SweepFinding(lease_id, "orphan_unresolved", row))\n            continue\n        holder, epoch = row\n',
            '            row = ("holder-5", 45)\n        holder, epoch = row\n',
        ),
        (
            "M13 an unverified re-drive overwrites the record",
            "            store=_KeepOpenEvidence(cast(vt.ReconciliationStore, store)),\n",
            "            store=cast(vt.ReconciliationStore, store),\n",
        ),
        (
            "M13b the evidence store drops the CLEARED write",
            "        if (record.state,) == (vt.CLEARED,):\n            await self._store.write(record)\n",
            "        return None\n",
        ),
        (
            "M14 the stored record not reported",
            '            line["record"] = record.to_dict()\n',
            "            pass\n",
        ),
        (
            "M3 an unclearable record not marked unresolved",
            '            findings.append(SweepFinding(lease_id, "orphan_unresolved", row))\n',
            "",
        ),
        (
            "M4 another organization re-driven",
            "        if (record.organization_id, record.provider) != (org, LOCAL) or not {",
            "        if (record.provider,) != (LOCAL,) or not {",
        ),
        (
            "M5 worked leases re-driven twice",
            '    handled = {f.lease_id for f in findings}\n    try:\n        open_records = await getattr(store, "list_open")(LOCAL)',
            '    handled: set[str] = set()\n    try:\n        open_records = await getattr(store, "list_open")(LOCAL)',
        ),
        (
            "M6 an unreadable list read as none",
            'never "none open"\n        return await blocked("reconciliation_store_unavailable")\n    if not isinstance(open_records, list) or len(open_records) > MAX_OPEN_RECORDS:\n        return await blocked("reconciliation_store_unavailable")\n    leases:',
            'never "none open"\n        open_records = []\n    if not isinstance(open_records, list) or len(open_records) > MAX_OPEN_RECORDS:\n        return await blocked("reconciliation_store_unavailable")\n    leases:',
        ),
        (
            "M7 the lease's epoch not used",
            "            fencing_epoch=epoch,\n",
            "            fencing_epoch=epoch + 1,\n",
        ),
        (
            "M8 a missing lease read as a store fault",
            '    except LeaseStoreRefused:\n        return "lease_record_missing"\n',
            "",
        ),
        (
            "M9 a refused re-drive not alerted",
            '            await alert("orphan_termination_refused", lease_id)\n        findings.append(SweepFinding(lease_id, "orphan_unresolved", result.code))\n    return SweepResult(',
            '            pass\n        findings.append(SweepFinding(lease_id, "orphan_unresolved", result.code))\n    return SweepResult(',
        ),
        (
            "M10 terminations dropped when blocked",
            "            terminations=tuple(terminations),\n            provider=LOCAL,\n        )\n\n    built: list[object] = []",
            "            provider=LOCAL,\n        )\n\n    built: list[object] = []",
        ),
    ):
        mutant = _mutant(path, "sweeper_mutant_f1", old, new)
        try:
            flags = section_kr(mutant)
        except Exception:  # noqa: BLE001 -- a mutant that crashes is red
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))
    for tag, old, new in (
        (
            "M16 unresolved work left healthy",
            "        return ATTENTION if self.unresolved else SWEPT\n",
            "        return SWEPT\n",
        ),
        (
            "M17 an unattributed process flips health",
            "        return ATTENTION if self.unresolved else SWEPT\n",
            "        return ATTENTION if self.unresolved or self.needs_attention else SWEPT\n",
        ),
        (
            "M18 ATTENTION read as healthy",
            '    if (status,) == (SWEPT,):\n        return "healthy"\n    if (status,) == (ATTENTION,):\n        return "attention"\n',
            '    if status in (SWEPT, ATTENTION):\n        return "healthy"\n',
        ),
        (
            "M19 a BLOCKED pass reported as ATTENTION",
            "        if (self.status,) == (BLOCKED,):\n            return BLOCKED\n        return ATTENTION",
            "        return ATTENTION",
        ),
    ):
        mutant = _mutant(path, "sweeper_mutant_f1h", old, new)
        saved_sweeper = worker.sweeper
        worker.sweeper = mutant
        try:
            flags = section_h(mutant, worker)
        except Exception:  # noqa: BLE001
            flags = [False]
        finally:
            worker.sweeper = saved_sweeper
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))
    main_path = "workers/training/__main__.py"
    for tag, old, new in (
        (
            "M20 the liveness file records the status, not the health",
            "                _write_liveness(liveness, result.health, time.time())\n",
            '                _write_liveness(liveness, str(line["status"]), time.time())\n',
        ),
    ):
        mutant = _mutant(main_path, "worker_mutant_f1h", old, new)
        try:
            flags = section_h(sw, mutant)
        except Exception:  # noqa: BLE001
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))
    for tag, old, new in (
        (
            "M15 the sweeper parses the listing itself (the pid leaks)",
            "    devices = compute_app_devices(done.stdout)\n    if devices is None or not all(sweeper.GPU_UUID.fullmatch(d) for d in devices):\n",
            "    devices = tuple(x.strip() for x in done.stdout.splitlines() if x.strip())\n    if devices is None:\n",
        ),
    ):
        mutant = _mutant(main_path, "worker_mutant_f1g", old, new)
        try:
            flags = section_g(mutant)
        except Exception:  # noqa: BLE001
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))
    for tag, old, new in (
        (
            "M11 the CLI wires no lease store",
            '                leases_for=lambda org: cast(\n                    "sweeper.LocalLeases", LEASE_STORE(environ, _canonical_uuid(org))\n                ),\n',
            "",
        ),
    ):
        mutant = _mutant(main_path, "worker_mutant_f1", old, new)
        try:
            flags = section_w(mutant)
        except Exception:  # noqa: BLE001
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))


def main() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        section_kr()
        section_a()
        section_w()
        section_g()
        section_p()
        section_h()
        section_hc()
        section_m()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} of {CHECKS[0]} checks failed")
        raise SystemExit(1)
    print(f"{CID}: {CHECKS[0]}/{CHECKS[0]} checks pass")


if __name__ == "__main__":
    main()
