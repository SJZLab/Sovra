#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,assignment,misc,no-untyped-def,var-annotated,call-arg,return-value,method-assign"
# ruff: noqa: E501
"""FTF-0808 negative-test proof (no network, no cluster, no GPU): verified termination
compensation and reconciliation over the real FTF-0803 and FTF-0804 result types.

A  request validation: every malformed id / provider / bound is `invalid_request` with NO store
   or provider call;
B  write-ahead: the TERMINATING intent is stored before the first provider call; an unwritable
   store refuses and terminates nothing;
C  verified clearance: a verified terminate AND an absent read-back clear; a present or unreadable
   read-back is retried, never cleared; an unverified terminate is retried;
D  bounded retry: attempts, deadline and back-off are capped; only classified transient answers
   are retried; a non-transient refusal or block stops at once; exhaustion is
   RECONCILIATION_REQUIRED with an open pending charge and ONE alert;
E  unknown is not success: provider exceptions, malformed answers and an unreadable inventory never
   clear; an alert that cannot be delivered is reported, the state is unchanged; an unwritable
   record is reported;
F  replay: CLEARED replays with no provider call; RECONCILIATION_REQUIRED / TERMINATING are
   worked again; a not-found terminate clears only with the recorded intent and an absent read-back;
G  cleanup authority: a local request must name its holder and is terminated only when a
   readable pre-read shows exactly that holder (another holder: mismatch; unreadable: unverified;
   both before any write or terminate); a BYOC request carries no holder (its authority is the
   provider's signed identity, so job_not_found + absent read-back is the only not-found clearance);
H  real providers: the adapters over the real `LocalNvidiaProvider` (store-backed) and the real
   BYOC result types.

Run: `uv run python3 tests/tasks/test_ftf_0808.py`
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from workers.training import byoc_kubernetes_provider as bp  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import verified_termination as vt  # noqa: E402

CID = "FTF-0808"
FAILURES: list[str] = []
CHECKS = [0]
LEASE = "11111111-2222-4333-8444-555555555555"


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def request(**kw: Any) -> vt.TerminationRequest:
    base: dict[str, Any] = {
        "organization_id": "org-1",
        "project_id": "proj-1",
        "job_id": "job-1",
        "lease_id": LEASE,
        "provider": "byoc_kubernetes",
        "request_id": "req-1",
    }
    # FTF-0802-F1: a local request names its lease's fencing epoch (required); the lease rows in
    # this proof are at epoch 1. An explicit `fencing_epoch=` (None included) is kept as given.
    if kw.get("provider") == "local_nvidia" and "fencing_epoch" not in kw:
        base["fencing_epoch"] = 1
    base.update(kw)
    return vt.TerminationRequest(**base)


class Provider:
    """A scripted provider port: answers are consumed in order, the last repeats."""

    def __init__(self, terminates: list[Any], inventories: list[Any]) -> None:
        self.terminates = terminates
        self.inventories = inventories
        self.terminate_calls = 0
        self.inventory_calls = 0
        self.order: list[str] = []

    async def terminate(self, lease_id: str) -> Any:
        i = min(self.terminate_calls, len(self.terminates) - 1)
        self.terminate_calls += 1
        self.order.append("terminate")
        item = self.terminates[i]
        if isinstance(item, BaseException):
            raise item
        return item

    async def inventory(self, lease_id: str) -> Any:
        i = min(self.inventory_calls, len(self.inventories) - 1)
        self.inventory_calls += 1
        self.order.append("inventory")
        item = self.inventories[i]
        if isinstance(item, BaseException):
            raise item
        return item


class Store:
    def __init__(
        self, prior: Any = None, fail_on: tuple[str, ...] = (), fail_read: bool = False
    ) -> None:
        self.prior = prior
        self.written: list[vt.ReconciliationRecord] = []
        self.fail_on = fail_on
        self.fail_read = fail_read
        self.provider: Provider | None = None
        self.terminates_at_first_write: int | None = None

    async def read(self, key: str) -> Any:
        if self.fail_read:
            raise RuntimeError("store down")
        return self.prior

    async def write(self, record: vt.ReconciliationRecord) -> None:
        if self.provider is not None and not self.written:
            self.terminates_at_first_write = getattr(self.provider, "terminate_calls", None)
        if record.state in self.fail_on:
            raise RuntimeError("store write failed")
        self.written.append(record)


class Alerts:
    def __init__(self, fail: bool = False) -> None:
        self.alerts: list[vt.ReconciliationAlert] = []
        self.fail = fail

    async def raise_alert(self, alert: vt.ReconciliationAlert) -> None:
        if self.fail:
            raise RuntimeError("pager down")
        self.alerts.append(alert)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


OK = vt.TerminationOutcome(kind=vt.OutcomeKind.TERMINATED, verified=True)
UNVERIFIED = vt.TerminationOutcome(kind=vt.OutcomeKind.TERMINATED, verified=False)
ABSENT = vt.Inventory(kind=vt.InventoryKind.ABSENT)
PRESENT = vt.Inventory(kind=vt.InventoryKind.PRESENT)
UNKNOWN = vt.Inventory(kind=vt.InventoryKind.UNKNOWN, code="cluster_unreachable")


def blocked(code: str) -> vt.TerminationOutcome:
    return vt.TerminationOutcome(kind=vt.OutcomeKind.BLOCKED, code=code)


def refused(code: str) -> vt.TerminationOutcome:
    return vt.TerminationOutcome(kind=vt.OutcomeKind.REFUSED, code=code)


def go(
    req: vt.TerminationRequest,
    provider: Provider,
    store: Store | None = None,
    alerts: Alerts | None = None,
    clock: Clock | None = None,
    events: list[Any] | None = None,
) -> tuple[vt.TerminationResult, Store, Alerts, Clock]:
    store = store or Store()
    alerts = alerts or Alerts()
    clock = clock or Clock()
    store.provider = provider
    sink = events.append if events is not None else None
    kwargs: dict[str, Any] = {}
    if sink is not None:
        kwargs["on_event"] = sink
    result = run(
        vt.terminate_and_verify(
            req,
            provider=provider,
            store=store,
            alerts=alerts,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            **kwargs,
        )
    )
    return result, store, alerts, clock


def part_a_validation() -> None:
    bad = [
        ("organization_id", ""),
        ("organization_id", "a b"),
        ("project_id", "x" * 129),
        ("job_id", None),
        ("lease_id", "../x"),
        ("request_id", 5),
        ("provider", "aws"),
        ("holder_ref", ""),
        ("max_attempts", 0),
        ("max_attempts", vt.MAX_ATTEMPTS_CAP + 1),
        ("max_attempts", True),
        ("deadline_seconds", 0),
        ("deadline_seconds", vt.DEADLINE_CAP_SECONDS + 1),
        ("backoff_seconds", 0),
        ("backoff_seconds", vt.BACKOFF_CAP_SECONDS + 1),
        ("backoff_seconds", True),
    ]
    for field, value in bad:
        p = Provider([OK], [ABSENT])
        result, store, alerts, _ = go(request(**{field: value}), p)
        check(
            f"A-{field}",
            f"{field}={value!r} is invalid_request with no store or provider call",
            result.status == vt.REFUSED
            and result.code == "invalid_request"
            and p.order == []
            and store.written == []
            and alerts.alerts == [],
        )
    for field, value in (
        ("max_attempts", vt.MAX_ATTEMPTS_CAP),
        ("deadline_seconds", vt.DEADLINE_CAP_SECONDS),
        ("backoff_seconds", vt.BACKOFF_CAP_SECONDS),
        ("max_attempts", 1),
    ):
        result, *_ = go(request(**{field: value}), Provider([OK], [ABSENT]))
        check(
            f"A-edge-{field}",
            f"{field}={value} is accepted at its edge",
            result.status == vt.CLEARED,
        )
    mine = vt.Inventory(kind=vt.InventoryKind.PRESENT, holder_ref="holder-1")
    result, *_ = go(
        request(provider="local_nvidia", holder_ref="holder-1"), Provider([OK], [mine, ABSENT])
    )
    check("A-holder", "a valid holder is accepted", result.status == vt.CLEARED)
    for bad_holder in ("", "a b", 5, "x" * 129, "h\n"):
        p = Provider([OK], [mine, ABSENT])
        result, *_ = go(request(provider="local_nvidia", holder_ref=bad_holder), p)
        check(
            f"A-holder-bad-{bad_holder!r}",
            "a malformed holder is invalid_request",
            result.code == "invalid_request" and p.order == [],
        )
    # FTF-0802-F1: a local request must name its lease's fencing epoch, an int in 1..2**63-1;
    # a BYOC request may name one (same bounds).
    for provider_kw, bad_epoch in (
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, None),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, 0),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, -1),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, 2**63),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, True),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, "1"),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, 1.0),
        ({}, 0),
        ({}, 2**63),
        ({}, True),
    ):
        p = Provider([OK], [mine, ABSENT])
        result, store, alerts, _ = go(request(**provider_kw, fencing_epoch=bad_epoch), p)
        check(
            f"A-epoch-bad-{provider_kw.get('provider', 'byoc')}-{bad_epoch!r}",
            "a missing or malformed fencing epoch is invalid_request with no store or provider call",
            result.status == vt.REFUSED
            and result.code == "invalid_request"
            and p.order == []
            and store.written == []
            and alerts.alerts == [],
        )
    for provider_kw, edge in (
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, 1),
        ({"provider": "local_nvidia", "holder_ref": "holder-1"}, 2**63 - 1),
        ({}, 1),
    ):
        p = Provider([OK], [mine, ABSENT] if provider_kw else [ABSENT])
        result, *_ = go(request(**provider_kw, fencing_epoch=edge), p)
        check(
            f"A-epoch-edge-{provider_kw.get('provider', 'byoc')}-{edge}",
            "a fencing epoch at its edge is accepted",
            result.status == vt.CLEARED,
        )
    for kw in ({"provider": "local_nvidia"}, {"holder_ref": "holder-1"}):
        p = Provider([OK], [mine, ABSENT])
        result, store, *_ = go(request(**kw), p)
        check(
            f"A-holder-shape-{sorted(kw)[0]}",
            "a local request without a holder, or a BYOC request with one, is invalid",
            result.code == "invalid_request" and p.order == [] and store.written == [],
        )


def part_b_write_ahead() -> None:
    p = Provider([OK], [ABSENT])
    store = Store()
    result, store, _, _ = go(request(), p, store)
    check(
        "B1",
        "the TERMINATING intent is written before the first terminate",
        store.terminates_at_first_write == 0,
    )
    check(
        "B2",
        "intent first, then the CLEARED record",
        [r.state for r in store.written] == [vt.TERMINATING, vt.CLEARED],
    )
    p = Provider([OK], [ABSENT])
    result, store, alerts, _ = go(request(), p, Store(fail_on=(vt.TERMINATING,)))
    check(
        "B3",
        "an unwritable intent refuses and terminates nothing",
        result.status == vt.REFUSED
        and result.code == "reconciliation_store_unavailable"
        and p.terminate_calls == 0
        and alerts.alerts == [],
    )
    p = Provider([OK], [ABSENT])
    result, *_ = go(request(), p, Store(fail_read=True))
    check(
        "B4",
        "an unreadable store refuses and terminates nothing",
        result.code == "reconciliation_store_unavailable" and p.terminate_calls == 0,
    )


def part_c_verified_clearance() -> None:
    p = Provider([OK], [ABSENT])
    result, store, alerts, _ = go(request(), p)
    check(
        "C1",
        "verified terminate + absent read-back = CLEARED, no open charge, no alert",
        result.status == vt.CLEARED
        and result.attempts == 1
        and not result.pending_charges_open
        and store.written[-1].state == vt.CLEARED
        and not store.written[-1].pending_charges_open
        and alerts.alerts == [],
    )
    check("C2", "the read-back follows the terminate", p.order == ["terminate", "inventory"])
    p = Provider([OK], [PRESENT, ABSENT])
    result, *_ = go(request(), p)
    check(
        "C3",
        "a read-back that shows the resource is retried, then clears",
        result.status == vt.CLEARED and result.attempts == 2,
    )
    p = Provider([OK], [PRESENT])
    result, store, alerts, _ = go(request(), p)
    check(
        "C4",
        "a resource still present after every attempt is RECONCILIATION_REQUIRED, never CLEARED",
        result.status == vt.RECONCILIATION_REQUIRED
        and result.attempts == 3
        and result.code == "attempts_exhausted"
        and result.pending_charges_open
        and len(alerts.alerts) == 1,
    )
    p = Provider([OK], [UNKNOWN])
    result, *_ = go(request(), p)
    check("C5", "an unreadable read-back never clears", result.status == vt.RECONCILIATION_REQUIRED)
    p = Provider([OK], [RuntimeError("probe died")])
    result, *_ = go(request(), p)
    check(
        "C6",
        "a read-back that raises never clears",
        result.status == vt.RECONCILIATION_REQUIRED and result.attempts == 3,
    )
    p = Provider([UNVERIFIED], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "C7",
        "a terminate the provider did not verify never clears, even with an absent read-back",
        result.status == vt.RECONCILIATION_REQUIRED
        and p.inventory_calls == 0
        and result.attempts == 3
        and result.code == "attempts_exhausted",
    )
    p = Provider([blocked("termination_unverified"), OK], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "C8",
        "termination_unverified is transient: retried, then cleared",
        result.status == vt.CLEARED and result.attempts == 2,
    )
    p = Provider([OK], ["not-an-inventory"])
    result, *_ = go(request(), p)
    check(
        "C9",
        "a malformed inventory answer never clears",
        result.status == vt.RECONCILIATION_REQUIRED,
    )
    p = Provider([OK], [vt.Inventory(kind="bogus")])
    result, *_ = go(request(), p)
    check(
        "C10",
        "an inventory with an unknown kind never clears",
        result.status == vt.RECONCILIATION_REQUIRED,
    )


def part_d_bounded_retry() -> None:
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, store, alerts, clock = go(request(max_attempts=4, backoff_seconds=2), p)
    check("D1", "exactly max_attempts attempts", p.terminate_calls == 4 and result.attempts == 4)
    check("D2", "doubling back-off between attempts only", clock.sleeps == [2, 4, 8])
    check(
        "D3",
        "exhaustion is RECONCILIATION_REQUIRED with the charge open and one alert",
        result.status == vt.RECONCILIATION_REQUIRED
        and result.pending_charges_open
        and len(alerts.alerts) == 1
        and result.alert_delivered,
    )
    check(
        "D4",
        "the stored record keeps the state",
        store.written[-1].state == vt.RECONCILIATION_REQUIRED
        and store.written[-1].pending_charges_open
        and store.written[-1].attempts == 4,
    )
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    _, _, _, clock = go(request(max_attempts=5, backoff_seconds=vt.BACKOFF_CAP_SECONDS), p)
    check("D5", "back-off never exceeds its cap", max(clock.sleeps) == vt.BACKOFF_CAP_SECONDS)
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, _, _, clock = go(request(max_attempts=5, backoff_seconds=10, deadline_seconds=15), p)
    check(
        "D6",
        "the deadline stops further attempts",
        result.code == "deadline_exceeded" and p.terminate_calls == 2 and result.attempts == 2,
    )
    for code in ("job_create_failed", "gpu_isolation_violated", "cluster_permission_denied"):
        p = Provider([blocked(code)], [ABSENT])
        result, _, alerts, _ = go(request(), p)
        check(
            f"D7-{code}",
            f"{code} is not transient: one attempt, termination_blocked, alerted",
            p.terminate_calls == 1
            and result.code == "termination_blocked"
            and len(alerts.alerts) == 1,
        )
    for code in ("holder_conflict", "invalid_request"):
        p = Provider([refused(code)], [ABSENT])
        result, _, _, _ = go(request(), p)
        check(
            f"D8-{code}",
            f"{code} stops at once as termination_refused",
            p.terminate_calls == 1
            and result.code == "termination_refused"
            and result.status == vt.RECONCILIATION_REQUIRED,
        )
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, *_ = go(request(max_attempts=1), p)
    check(
        "D9",
        "max_attempts=1 makes one attempt and never sleeps",
        p.terminate_calls == 1 and result.attempts == 1,
    )


def part_e_unknown_is_not_success() -> None:
    p = Provider([RuntimeError("boom")], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "E1",
        "a provider exception is retried and never clears",
        result.status == vt.RECONCILIATION_REQUIRED and p.terminate_calls == 3,
    )
    p = Provider([RuntimeError("boom"), OK], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "E2",
        "an exception then a verified terminate clears",
        result.status == vt.CLEARED and result.attempts == 2,
    )
    p = Provider(["garbage"], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "E3",
        "a malformed terminate answer never clears",
        result.status == vt.RECONCILIATION_REQUIRED,
    )
    p = Provider([vt.TerminationOutcome(kind=vt.OutcomeKind.BLOCKED, code="Bad Code!")], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "E4",
        "an unclassified code stops as termination_blocked, one attempt",
        p.terminate_calls == 1 and result.code == "termination_blocked",
    )
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, store, alerts, _ = go(request(), p, alerts=Alerts(fail=True))
    check(
        "E5",
        "an undeliverable alert is reported and does not change the state",
        result.status == vt.RECONCILIATION_REQUIRED
        and result.alert_raised
        and not result.alert_delivered
        and store.written[-1].state == vt.RECONCILIATION_REQUIRED,
    )
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, store, alerts, _ = go(request(), p, Store(fail_on=(vt.RECONCILIATION_REQUIRED,)))
    check(
        "E6",
        "an unwritable reconciliation record is reported, still alerted, never CLEARED",
        result.status == vt.RECONCILIATION_REQUIRED
        and result.code == "reconciliation_record_unwritten"
        and result.record is None
        and len(alerts.alerts) == 1,
    )
    p = Provider([OK], [ABSENT])
    result, store, alerts, _ = go(request(), p, Store(fail_on=(vt.CLEARED,)))
    check(
        "E7",
        "a CLEARED record that cannot be saved is not reported as cleared",
        result.status == vt.RECONCILIATION_REQUIRED
        and result.code == "reconciliation_record_unwritten"
        and result.pending_charges_open
        and len(alerts.alerts) == 1,
    )
    events: list[Any] = []

    def boom(_event: Any) -> None:
        raise RuntimeError("sink down")

    p = Provider([OK], [ABSENT])
    store = Store()
    result = run(
        vt.terminate_and_verify(request(), provider=p, store=store, alerts=Alerts(), on_event=boom)
    )
    check("E8", "a failing event sink never changes the result", result.status == vt.CLEARED)
    p = Provider([blocked("cluster_unreachable"), OK], [ABSENT])
    go(request(), p, events=events)
    names = [e["event"] for e in events]
    check(
        "E9",
        "content-free events per attempt",
        names == ["terminate_retry", "cleared"]
        and all(
            set(e) == {"event", "request_id", "job_id", "provider", "attempt", "code"}
            for e in events
        ),
    )


def part_f_replay() -> None:
    cleared = vt.ReconciliationRecord(
        key=request().key(),
        organization_id="org-1",
        project_id="proj-1",
        job_id="job-1",
        lease_id=LEASE,
        provider="byoc_kubernetes",
        state=vt.CLEARED,
        attempts=2,
        last_code="verified_absent",
        pending_charges_open=False,
        request_id="req-0",
    )
    p = Provider([OK], [ABSENT])
    result, store, _, _ = go(request(), p, Store(prior=cleared))
    check(
        "F1",
        "a stored CLEARED replays with no provider call and no write",
        result.status == vt.CLEARED and result.replayed and p.order == [] and store.written == [],
    )
    for state, charge in ((vt.RECONCILIATION_REQUIRED, True), (vt.TERMINATING, True)):
        prior = vt.ReconciliationRecord(
            **{**cleared.__dict__, "state": state, "pending_charges_open": charge}
        )
        p = Provider([OK], [ABSENT])
        result, *_ = go(request(), p, Store(prior=prior))
        check(
            f"F2-{state}",
            f"a stored {state} is worked again",
            result.status == vt.CLEARED and p.terminate_calls == 1 and not result.replayed,
        )
    p = Provider([refused("job_not_found")], [ABSENT])
    result, store, *_ = go(request(), p)
    check(
        "F3",
        "a not-found terminate with this activity's intent and an absent read-back clears",
        result.status == vt.CLEARED and store.written[0].state == vt.TERMINATING,
    )
    for inv in (PRESENT, UNKNOWN):
        p = Provider([refused("job_not_found")], [inv])
        result, *_ = go(request(), p)
        check(
            f"F4-{inv.kind}",
            f"a not-found terminate with a {inv.kind} read-back never clears",
            result.status == vt.RECONCILIATION_REQUIRED,
        )
    for bad in ("cleared", "x"):
        try:
            vt.ReconciliationRecord(
                **{
                    **cleared.__dict__,
                    "state": bad if bad == "x" else vt.CLEARED,
                    "pending_charges_open": bad == "cleared",
                }
            )
        except ValueError:
            check(f"F5-{bad}", "an inconsistent record cannot be built", True)
        else:
            check(f"F5-{bad}", "an inconsistent record cannot be built", False)
    try:
        vt.ReconciliationRecord(
            **{
                **cleared.__dict__,
                "state": vt.RECONCILIATION_REQUIRED,
                "pending_charges_open": False,
            }
        )
    except ValueError:
        check("F6", "an unresolved record with its charge closed cannot be built", True)
    else:
        check("F6", "an unresolved record with its charge closed cannot be built", False)


def part_g_authority() -> None:
    other = vt.Inventory(kind=vt.InventoryKind.PRESENT, holder_ref="holder-other")
    p = Provider([OK], [other])
    result, store, alerts, _ = go(request(provider="local_nvidia", holder_ref="holder-1"), p)
    check(
        "G1",
        "a lease held by another holder is refused before any terminate or write",
        result.status == vt.REFUSED
        and result.code == "cleanup_owner_mismatch"
        and p.terminate_calls == 0
        and store.written == []
        and alerts.alerts == [],
    )
    mine = vt.Inventory(kind=vt.InventoryKind.PRESENT, holder_ref="holder-1")
    p = Provider([OK], [mine, ABSENT])
    result, *_ = go(request(provider="local_nvidia", holder_ref="holder-1"), p)
    check(
        "G2", "the right holder terminates", result.status == vt.CLEARED and p.terminate_calls == 1
    )
    p = Provider([OK], [ABSENT])
    result, *_ = go(request(), p)
    check("G3", "without a holder no pre-read is made", p.order == ["terminate", "inventory"])


# --- Real providers ----------------------------------------------------------------------------


class Leases:
    def __init__(self, holder: str = "holder-1") -> None:
        self.row = lp.LeaseRow(
            lease_id=LEASE,
            holder_ref=holder,
            state="active",
            device_index=0,
            device_uuid="GPU-1",
            device_name="A100",
            device_memory_total_bytes=80 * 1024**3,
            min_vram_bytes=1,
            fencing_epoch=1,
            acquired_at="2026-12-02T00:00:00Z",
            released_at=None,
        )
        self.release_calls = 0
        self.release_args: list[tuple[str, int]] = []

    def acquire(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("not used")

    def get(self, lease_id: uuid.UUID) -> lp.LeaseRow:
        if str(lease_id) != LEASE:
            raise lp.LeaseStoreRefused("lease_not_found")
        return self.row

    def release(self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int) -> Any:
        # FTF-0802-F1: the release is bound to the lease's holder AND fencing epoch.
        self.release_calls += 1
        self.release_args.append((holder_ref, fencing_epoch))
        if str(lease_id) != LEASE:
            raise lp.LeaseStoreRefused("lease_not_found")
        if holder_ref != self.row.holder_ref:
            raise lp.LeaseStoreRefused("lease_holder_mismatch")
        if fencing_epoch != self.row.fencing_epoch:
            raise lp.LeaseStoreRefused("stale_epoch")
        already = self.row.state == "released"
        if not already:
            self.row = lp.LeaseRow(
                **{**self.row.__dict__, "state": "released", "released_at": "2026-12-02T00:01:00Z"}
            )
        return self.row, already


# FTF-0802-F1 (CLAUDE.md "GPU evidence until release"): the local terminate's nvidia-smi probes
# are SIMULATED by a scripted HostAccess; the trainer facts and kill-and-verify are fakes. Production
# never fakes a GPU (the product path leaves `host` None and probes the real machine).
GPU_LIST_ARGV = ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader")
GPU_APPS_ARGV = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader")


class ScriptedHost:
    """A simulated host: scripted `nvidia-smi` answers. `gpus` is the device list, `apps` the
    compute-apps listing; a None answer exits nonzero."""

    def __init__(self, gpus: str | None = "GPU-1\n", apps: str | None = "") -> None:
        self.answers = {GPU_LIST_ARGV: gpus, GPU_APPS_ARGV: apps}
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Any, timeout: float) -> Any:
        from workers.training.nvidia_environment_validation import CommandResult

        argv = tuple(argv)
        self.calls.append(argv)
        out = self.answers.get(argv)
        if out is None:
            return CommandResult(returncode=9, stdout="", stderr="simulated failure")
        return CommandResult(returncode=0, stdout=out, stderr="")

    def system(self) -> str:
        return "Linux"

    def read_text(self, path: str) -> str | None:
        return None

    def exists(self, path: str) -> bool:
        return False


def trainer_identity() -> Any:
    from workers.training import process_identity as pi

    return pi.TrainerIdentity(
        host_id="h" * 64, boot_id="boot-1", pgid=4242, leader_pid=4242, leader_start_ticks=99
    )


class Facts:
    """Fake termination facts: the trainers recorded for the lease and whether it is reap-due."""

    def __init__(self, trainers: list[Any], reap_due: bool = False, fail: bool = False) -> None:
        self._trainers, self._due, self._fail = trainers, reap_due, fail
        self.asked: list[str] = []

    def trainers(self, lease_id: uuid.UUID) -> list[Any]:
        self.asked.append(str(lease_id))
        if self._fail:
            raise RuntimeError("trainer store down")
        return list(self._trainers)

    def reap_due(self, lease_id: uuid.UUID) -> bool:
        return self._due


class Killer:
    """Fake kill-and-verify: answers a scripted verdict and records who it was asked to kill."""

    def __init__(self, verdict: str = "gone") -> None:
        self.verdict = verdict
        self.killed: list[Any] = []

    def __call__(self, identity: Any) -> str:
        self.killed.append(identity)
        return self.verdict


def local_provider(tmp: str, leases: Any, **kw: Any) -> lp.LocalNvidiaProvider:
    return lp.LocalNvidiaProvider(
        approved_paths=lp.ApprovedLocalPaths((tmp,)),
        work_dir=tmp,
        min_free_storage_bytes=1,
        object_store=None,
        lease_store=leases,
        **kw,
    )


def part_h_real_providers() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        leases = Leases()
        host = ScriptedHost(gpus="GPU-0\nGPU-1\n", apps="GPU-0, 777\n")
        killer = Killer("gone")
        facts = Facts([trainer_identity()])
        provider = local_provider(
            tmp, leases, host=host, termination_facts=facts, kill_and_verify=killer
        )
        port = vt.adapt_local_nvidia_provider(provider)
        result, store, alerts, _ = go(request(provider="local_nvidia", holder_ref="holder-1"), port)
        check(
            "H1",
            "the real LocalNvidiaProvider lease is released and read back released ONLY after "
            "the trainer is killed and verified gone and the device is verified free (simulated "
            "nvidia-smi: this host lists the device, no compute app on it)",
            result.status == vt.CLEARED
            and leases.row.state == "released"
            and killer.killed == [trainer_identity()]
            and facts.asked == [LEASE]
            and host.calls == [GPU_LIST_ARGV, GPU_APPS_ARGV]
            and result.pending_charges_open is False,
        )
        check(
            "H2",
            "the lease store saw exactly one release, bound to the holder and fencing epoch",
            leases.release_calls == 1 and leases.release_args == [("holder-1", 1)],
        )
        # FTF-0802-F1 (the decertifying fault): a local terminate that cannot verify the device
        # free never clears. Each case: RECONCILIATION_REQUIRED, charge open, lease still active
        # and never released; the provider's own answer names why.
        unverifiable = (
            ("no-facts", {"termination_facts": None}, "trainer_store_not_configured"),
            (
                "trainer-unverified",
                {"kill_and_verify": Killer("unverified")},
                "trainer_unverified",
            ),
            (
                "trainer-another-host",
                {"kill_and_verify": Killer("another_host")},
                "lease_on_another_host",
            ),
            (
                "device-busy",
                {"host": ScriptedHost(apps="GPU-1, 4242\n")},
                "device_still_in_use",
            ),
            (
                "device-on-another-host",
                {"host": ScriptedHost(gpus="GPU-9\n")},
                "lease_on_another_host",
            ),
            ("gpu-list-unreadable", {"host": ScriptedHost(gpus=None)}, "gpu_probe_unreadable"),
            ("apps-unreadable", {"host": ScriptedHost(apps=None)}, "gpu_probe_unreadable"),
            ("apps-malformed", {"host": ScriptedHost(apps="GPU-1\n")}, "gpu_probe_unreadable"),
            (
                "facts-unavailable",
                {"termination_facts": Facts([], fail=True)},
                "trainer_store_unavailable",
            ),
            (
                "no-trainer-not-due",
                {"termination_facts": Facts([], reap_due=False)},
                "lease_not_expired",
            ),
        )
        for name, override, provider_code in unverifiable:
            kw: dict[str, Any] = {
                "host": ScriptedHost(),
                "termination_facts": Facts([trainer_identity()]),
                "kill_and_verify": Killer("gone"),
            }
            kw.update(override)
            held = Leases()
            prov = local_provider(tmp, held, **kw)
            direct = prov.terminate_now(LEASE, holder_ref="holder-1", fencing_epoch=1)
            check(
                f"H1-blocked-{name}",
                f"the provider answers BLOCKED {provider_code} and releases nothing",
                isinstance(direct, lp.TerminationBlocked)
                and direct.status == "BLOCKED"
                and direct.code == provider_code
                and direct.code in lp.TERMINATION_BLOCKED_CODES
                and held.release_calls == 0
                and held.row.state == "active",
            )
            result, store, alerts, _ = go(
                request(provider="local_nvidia", holder_ref="holder-1"),
                vt.adapt_local_nvidia_provider(prov),
            )
            check(
                f"H1-reconcile-{name}",
                "an unverifiable local terminate is RECONCILIATION_REQUIRED with the charge open, "
                "never CLEARED; the lease stays held",
                result.status == vt.RECONCILIATION_REQUIRED
                and result.code == "termination_blocked"
                and result.pending_charges_open is True
                and result.record is not None
                and result.record.pending_charges_open is True
                and len(alerts.alerts) == 1
                and held.release_calls == 0
                and held.row.state == "active",
            )
        # A lease with no recorded trainer but past its expiry + grace is reaped once the device
        # reads free.
        held = Leases()
        result, *_ = go(
            request(provider="local_nvidia", holder_ref="holder-1"),
            vt.adapt_local_nvidia_provider(
                local_provider(
                    tmp,
                    held,
                    host=ScriptedHost(),
                    termination_facts=Facts([], reap_due=True),
                    kill_and_verify=Killer("unverified"),
                )
            ),
        )
        check(
            "H1-reap-due",
            "no trainer recorded and reap-due: verified free, released, cleared",
            result.status == vt.CLEARED and held.release_args == [("holder-1", 1)],
        )
        # A stale caller (epoch 1 lease, request at epoch 2) never terminates or releases.
        held = Leases()
        killer = Killer("gone")
        result, *_ = go(
            request(provider="local_nvidia", holder_ref="holder-1", fencing_epoch=2),
            vt.adapt_local_nvidia_provider(
                local_provider(
                    tmp,
                    held,
                    host=ScriptedHost(),
                    termination_facts=Facts([trainer_identity()]),
                    kill_and_verify=killer,
                )
            ),
        )
        check(
            "H1-stale-epoch",
            "a request at another fencing epoch kills nothing, releases nothing, never clears",
            result.status == vt.RECONCILIATION_REQUIRED
            and result.code == "termination_refused"
            and result.pending_charges_open is True
            and killer.killed == []
            and held.release_calls == 0
            and held.row.state == "active",
        )
        leases2 = Leases()
        provider2 = local_provider(
            tmp,
            leases2,
            host=ScriptedHost(),
            termination_facts=Facts([trainer_identity()]),
            kill_and_verify=Killer("gone"),
        )
        result, *_ = go(
            request(provider="local_nvidia", holder_ref="holder-2"),
            vt.adapt_local_nvidia_provider(provider2),
        )
        check(
            "H3b",
            "an active lease of another holder is refused and still active",
            result.code == "cleanup_owner_mismatch"
            and leases2.row.state == "active"
            and leases2.release_calls == 0,
        )
        no_store = lp.LocalNvidiaProvider(
            approved_paths=lp.ApprovedLocalPaths((tmp,)),
            work_dir=tmp,
            min_free_storage_bytes=1,
            object_store=None,
        )
        result, *_ = go(
            request(provider="local_nvidia", holder_ref="holder-1"),
            vt.adapt_local_nvidia_provider(no_store),
        )
        check(
            "H4",
            "a provider with no lease store never clears",
            result.status == vt.REFUSED and result.code == "cleanup_owner_unverified",
        )
        result, *_ = go(
            request(
                provider="local_nvidia",
                holder_ref="holder-1",
                lease_id="99999999-2222-4333-8444-555555555555",
            ),
            vt.adapt_local_nvidia_provider(provider2),
        )
        check(
            "H5",
            "a lease id the store does not know never clears",
            result.status == vt.REFUSED and result.code == "cleanup_owner_unverified",
        )

    class Byoc:
        def __init__(self, terminate: Any, status: Any) -> None:
            self._t, self._s = terminate, status

        async def terminate(self, lease_id: str, *, fencing_epoch: int | None = None) -> Any:
            return self._t

        async def get_status(self, lease_id: str) -> Any:
            return self._s

        async def job_lease_state(self, lease_id: str) -> str:
            # FTF-0808-P2-F1: the shared lease store, after a verified delete, shows it released.
            return "released"

    cancelled = bp.KubernetesJobCancelled(
        provider="byoc_kubernetes",
        status="TERMINATED",
        lease_id=LEASE,
        job_name="sovra-job-x",
        job_uid="uid",
        verified=True,
        terminated_at="2026-12-02T00:00:00Z",
    )
    gone = bp.KubernetesJobRefused(
        provider="byoc_kubernetes",
        status="REFUSED",
        operation="get_status",
        code="job_not_found",
        detail="",
    )
    running = bp.KubernetesJobStatus(
        provider="byoc_kubernetes",
        status="STATUS",
        lease_id=LEASE,
        job_name="sovra-job-x",
        job_uid="uid",
        state="running",
        active=1,
        ready=1,
        succeeded=0,
        failed=0,
        start_time=None,
        completion_time=None,
        observed_at="t",
    )
    unverified = bp.KubernetesJobBlocked(
        provider="byoc_kubernetes",
        status="BLOCKED",
        operation="terminate",
        code="termination_unverified",
        detail="d",
        blocked_external=False,
    )
    unreachable = bp.KubernetesJobBlocked(
        provider="byoc_kubernetes",
        status="BLOCKED",
        operation="get_status",
        code="cluster_unreachable",
        detail="d",
        blocked_external=True,
    )
    not_found_t = bp.KubernetesJobRefused(
        provider="byoc_kubernetes",
        status="REFUSED",
        operation="terminate",
        code="job_not_found",
        detail="",
    )
    result, *_ = go(request(), vt.adapt_byoc_provider(Byoc(cancelled, gone)))
    check(
        "H6",
        "BYOC verified TERMINATED + job_not_found read-back clears",
        result.status == vt.CLEARED,
    )
    result, *_ = go(request(), vt.adapt_byoc_provider(Byoc(cancelled, running)))
    check(
        "H7",
        "BYOC verified TERMINATED while the Job still reads back never clears",
        result.status == vt.RECONCILIATION_REQUIRED,
    )
    result, *_ = go(request(), vt.adapt_byoc_provider(Byoc(unverified, gone)))
    check(
        "H8",
        "BYOC termination_unverified never clears, even if the Job reads back gone",
        result.status == vt.RECONCILIATION_REQUIRED and result.attempts == 3,
    )
    result, *_ = go(request(), vt.adapt_byoc_provider(Byoc(cancelled, unreachable)))
    check(
        "H9",
        "an unreachable cluster on the read-back never clears",
        result.status == vt.RECONCILIATION_REQUIRED,
    )
    result, store, *_ = go(request(), vt.adapt_byoc_provider(Byoc(not_found_t, gone)))
    check(
        "H10",
        "BYOC job_not_found + absent read-back clears only after this activity's intent",
        result.status == vt.CLEARED and store.written[0].state == vt.TERMINATING,
    )
    result, *_ = go(request(), vt.adapt_byoc_provider(Byoc(not_found_t, unreachable)))
    check(
        "H11",
        "BYOC job_not_found with an unreadable read-back never clears",
        result.status == vt.RECONCILIATION_REQUIRED,
    )


def part_i_exactness() -> None:
    # exact records, results and alerts
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, store, alerts, _ = go(request(max_attempts=2), p)
    rec = {
        "key": "org-1/job-1/" + LEASE,
        "organization_id": "org-1",
        "project_id": "proj-1",
        "job_id": "job-1",
        "lease_id": LEASE,
        "provider": "byoc_kubernetes",
        "state": vt.RECONCILIATION_REQUIRED,
        "attempts": 2,
        "last_code": "attempts_exhausted",
        "pending_charges_open": True,
        "request_id": "req-1",
    }
    check("I1", "the stored record is exactly this", store.written[-1].to_dict() == rec)
    check(
        "I2",
        "the result is exactly this",
        result.to_dict()
        == {
            "status": vt.RECONCILIATION_REQUIRED,
            "code": "attempts_exhausted",
            "attempts": 2,
            "replayed": False,
            "pending_charges_open": True,
            "alert_raised": True,
            "alert_delivered": True,
            "record": rec,
        },
    )
    check(
        "I3",
        "the alert is exactly this",
        alerts.alerts[0].to_dict()
        == {
            "organization_id": "org-1",
            "project_id": "proj-1",
            "job_id": "job-1",
            "lease_id": LEASE,
            "provider": "byoc_kubernetes",
            "code": "attempts_exhausted",
            "attempts": 2,
            "request_id": "req-1",
        },
    )
    result, store, *_ = go(request(), Provider([OK], [ABSENT]))
    check(
        "I4",
        "a cleared result is exactly this",
        result.to_dict()["code"] == "cleared"
        and result.to_dict()["record"]["last_code"] == "verified_absent"
        and result.code == "cleared"
        and store.written[-1].last_code == "verified_absent",
    )
    result, store, *_ = go(request(), Provider([refused("job_not_found")], [ABSENT]))
    check(
        "I5",
        "an already-absent clear records its basis",
        store.written[-1].last_code == "already_absent" and result.code == "cleared",
    )
    result, *_ = go(request(max_attempts=0), Provider([OK], [ABSENT]))
    check(
        "I6",
        "a refusal carries its attempt count",
        result.attempts == 0 and result.to_dict()["record"] is None,
    )
    result, store, *_ = go(request(), Provider([blocked("job_create_failed")], [ABSENT]))
    check(
        "I7",
        "a stop records the stop code",
        store.written[-1].last_code == "termination_blocked"
        and result.code == "termination_blocked",
    )
    result, store, *_ = go(request(), Provider([refused("holder_conflict")], [ABSENT]))
    check(
        "I8",
        "a refusal stop records termination_refused",
        store.written[-1].last_code == "termination_refused",
    )
    result, store, *_ = go(request(), Provider([OK], [PRESENT]))
    check(
        "I9",
        "a present read-back is recorded as such on the way",
        store.written[-1].last_code == "attempts_exhausted",
    )
    # the key
    check("I10", "the key is org/job/lease", request().key() == "org-1/job-1/" + LEASE)
    # exact matching: no case or whitespace tolerance
    for bad in ("BYOC_KUBERNETES", " byoc_kubernetes", "byoc_kubernetes "):
        check(
            f"I11-{bad!r}",
            "the provider name is exact",
            go(request(provider=bad), Provider([OK], [ABSENT]))[0].code == "invalid_request",
        )
    for kind in (" absent", "ABSENT", "absent "):
        result, *_ = go(request(), Provider([OK], [vt.Inventory(kind=kind)]))
        check(
            f"I12-{kind!r}",
            "an inventory kind is exact",
            result.status == vt.RECONCILIATION_REQUIRED,
        )
        result, *_ = go(
            request(),
            Provider(
                [OK],
                [vt.Inventory(kind=kind.replace("absent", "present").replace("ABSENT", "PRESENT"))],
            ),
        )
        check(
            f"I12p-{kind!r}",
            "a malformed present kind is unreadable, not present",
            result.status == vt.RECONCILIATION_REQUIRED,
        )
    for kind in (" terminated", "TERMINATED", "terminated "):
        result, *_ = go(
            request(), Provider([vt.TerminationOutcome(kind=kind, verified=True)], [ABSENT])
        )
        check(
            f"I13-{kind!r}",
            "an outcome kind is exact",
            result.status == vt.RECONCILIATION_REQUIRED and result.attempts == 3,
        )
    for kind in (" refused", "REFUSED", "blocked "):
        p = Provider([vt.TerminationOutcome(kind=kind, code="job_not_found")], [ABSENT])
        result, *_ = go(request(), p)
        check(
            f"I14-{kind!r}",
            "a refused/blocked kind is exact",
            result.status == vt.RECONCILIATION_REQUIRED,
        )
    for code in (" cluster_unreachable", "CLUSTER_UNREACHABLE"):
        p = Provider([blocked(code)], [ABSENT])
        result, *_ = go(request(), p)
        check(
            f"I15-{code!r}",
            "a transient code is exact (anything else stops)",
            p.terminate_calls == 1 and result.code == "termination_blocked",
        )
    for code in (" job_not_found", "JOB_NOT_FOUND"):
        p = Provider([refused(code)], [ABSENT])
        result, *_ = go(request(), p)
        check(
            f"I16-{code!r}",
            "a not-found code is exact",
            result.status == vt.RECONCILIATION_REQUIRED and result.code == "termination_refused",
        )
    p = Provider([blocked("job_not_found")], [ABSENT])
    result, *_ = go(request(), p)
    check(
        "I17",
        "only a REFUSED not-found clears; a BLOCKED one does not",
        result.status == vt.RECONCILIATION_REQUIRED,
    )
    # holder compare is exact
    for held in ("HOLDER-1", " holder-1", "holder-1 "):
        p = Provider([OK], [vt.Inventory(kind=vt.InventoryKind.PRESENT, holder_ref=held)])
        result, *_ = go(request(provider="local_nvidia", holder_ref="holder-1"), p)
        check(
            f"I18-{held!r}", "the holder compare is exact", result.code == "cleanup_owner_mismatch"
        )
    # the deadline is inclusive of its edge
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, *_ = go(request(max_attempts=5, backoff_seconds=10, deadline_seconds=10), p)
    check(
        "I19",
        "an elapsed time equal to the deadline stops",
        result.code == "deadline_exceeded" and p.terminate_calls == 1,
    )
    p = Provider([blocked("cluster_unreachable")], [ABSENT])
    result, *_ = go(request(max_attempts=5, backoff_seconds=10, deadline_seconds=10.5), p)
    check("I20", "a deadline not yet reached allows another attempt", p.terminate_calls == 2)
    # inventory read-back falls back to unknown with its code
    check(
        "I21",
        "an unreadable inventory is unknown/inventory_unreadable",
        run(vt._safe_inventory(Provider([OK], [RuntimeError("x")]), LEASE))
        == vt.Inventory(kind=vt.InventoryKind.UNKNOWN, code="inventory_unreadable"),
    )
    check(
        "I22",
        "a malformed inventory is unknown/inventory_unreadable",
        run(vt._safe_inventory(Provider([OK], ["x"]), LEASE))
        == vt.Inventory(kind=vt.InventoryKind.UNKNOWN, code="inventory_unreadable"),
    )
    # the adapters, field for field
    from types import SimpleNamespace as NS

    class Scripted:
        def __init__(self, t: Any = None, s: Any = None) -> None:
            self.t, self.s = t, s
            self.terminate_kwargs: list[dict[str, Any]] = []

        async def terminate(self, lease_id: str, **kwargs: Any) -> Any:
            # FTF-0802-F1: local gets holder_ref + fencing_epoch, BYOC gets fencing_epoch.
            self.terminate_kwargs.append(kwargs)
            return self.t

        async def get_status(self, lease_id: str) -> Any:
            return self.s

        async def job_lease_state(self, lease_id: str) -> str:
            return "released"  # FTF-0808-P2-F1: the shared lease store shows the lease released

    # FTF-0802-F1: terminate_and_verify binds the local port to the request's holder and epoch;
    # an unbound local port refuses every terminate (J0 below).
    local_req = request(provider="local_nvidia", holder_ref="holder-1", fencing_epoch=7)
    local = lambda t=None, s=None: vt.bind_port(  # noqa: E731
        vt.adapt_local_nvidia_provider(Scripted(t, s)), local_req
    )
    byoc = lambda t=None, s=None: vt.adapt_byoc_provider(Scripted(t, s))  # noqa: E731
    term = lambda port: run(port.terminate(LEASE))  # noqa: E731
    inv = lambda port: run(port.inventory(LEASE))  # noqa: E731
    T = vt.TerminationOutcome
    Inv = vt.Inventory
    ok_local = NS(status="TERMINATED", state="released")
    unbound_provider = Scripted(ok_local)
    check(
        "J0a",
        "local: an unbound port refuses invalid_request and never calls the provider",
        term(vt.adapt_local_nvidia_provider(unbound_provider))
        == T(kind=vt.OutcomeKind.REFUSED, code="invalid_request")
        and unbound_provider.terminate_kwargs == [],
    )
    bound_provider = Scripted(ok_local)
    term(vt.bind_port(vt.adapt_local_nvidia_provider(bound_provider), local_req))
    check(
        "J0b",
        "local: the bound port passes the request's holder and fencing epoch to the provider",
        bound_provider.terminate_kwargs == [{"holder_ref": "holder-1", "fencing_epoch": 7}],
    )
    byoc_provider = Scripted(NS(status="TERMINATED", verified=True))
    term(vt.bind_port(vt.adapt_byoc_provider(byoc_provider), request(fencing_epoch=9)))
    term(vt.bind_port(vt.adapt_byoc_provider(byoc_provider), request()))
    check(
        "J0c",
        "byoc: the bound port passes the request's epoch (or None) to the provider",
        byoc_provider.terminate_kwargs == [{"fencing_epoch": 9}, {"fencing_epoch": None}],
    )
    check(
        "J1",
        "local: TERMINATED+released is verified",
        term(local(NS(status="TERMINATED", state="released")))
        == T(kind=vt.OutcomeKind.TERMINATED, verified=True),
    )
    check(
        "J2",
        "local: TERMINATED but not released is not terminated",
        term(local(NS(status="TERMINATED", state="active")))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )
    check(
        "J3",
        "local: released state alone is not a termination",
        term(local(NS(status="REFUSED", state="released", code="lease_not_found")))
        == T(kind=vt.OutcomeKind.REFUSED, code="lease_not_found"),
    )
    check(
        "J4",
        "local: a blocked answer",
        term(local(NS(status="BLOCKED", code="x_y"))) == T(kind=vt.OutcomeKind.BLOCKED, code="x_y"),
    )
    check(
        "J5",
        "local: a refusal without a str code",
        term(local(NS(status="REFUSED", code=None)))
        == T(kind=vt.OutcomeKind.REFUSED, code="provider_error"),
    )
    check(
        "J6",
        "local: an unknown status",
        term(local(NS(status="OTHER", code="x")))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )
    check(
        "J7",
        "local: status REFUSED is exact",
        term(local(NS(status=" refused", code="x")))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )
    check(
        "J8",
        "local inventory: released",
        inv(local(s=NS(status="STATUS", state="released", holder_ref="h")))
        == Inv(kind=vt.InventoryKind.ABSENT, holder_ref="h"),
    )
    check(
        "J9",
        "local inventory: active",
        inv(local(s=NS(status="STATUS", state="active", holder_ref="h")))
        == Inv(kind=vt.InventoryKind.PRESENT, holder_ref="h"),
    )
    check(
        "J10",
        "local inventory: odd state",
        inv(local(s=NS(status="STATUS", state="weird", holder_ref="h")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, holder_ref="h", code="inventory_unreadable"),
    )
    check(
        "J11",
        "local inventory: odd state, no holder",
        inv(local(s=NS(status="STATUS", state="weird", holder_ref=5)))
        == Inv(kind=vt.InventoryKind.UNKNOWN, holder_ref=None, code="inventory_unreadable"),
    )
    check(
        "J12",
        "local inventory: a refusal keeps its code",
        inv(local(s=NS(status="REFUSED", code="lease_not_found")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="lease_not_found"),
    )
    check(
        "J13",
        "local inventory: a refusal with no code",
        inv(local(s=NS(status="REFUSED")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="inventory_unreadable"),
    )
    check(
        "J14",
        "local inventory: a non-STATUS is never read as a state",
        inv(local(s=NS(status="OTHER", state="released", code="c")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="c"),
    )
    ok = NS(status="TERMINATED", verified=True)
    check(
        "J15",
        "byoc: TERMINATED+verified",
        term(byoc(ok)) == T(kind=vt.OutcomeKind.TERMINATED, verified=True),
    )
    check(
        "J16",
        "byoc: TERMINATED but not verified",
        term(byoc(NS(status="TERMINATED", verified=False)))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )
    check(
        "J17",
        "byoc: verified without TERMINATED",
        term(byoc(NS(status="X", verified=True, code="c")))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )
    check(
        "J18",
        "byoc: verified must be True, not truthy",
        term(byoc(NS(status="TERMINATED", verified=1)))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )
    check(
        "J19",
        "byoc: BLOCKED keeps its code",
        term(byoc(NS(status="BLOCKED", code="cluster_unreachable")))
        == T(kind=vt.OutcomeKind.BLOCKED, code="cluster_unreachable"),
    )
    check(
        "J20",
        "byoc inventory: STATUS is present",
        inv(byoc(s=NS(status="STATUS"))) == Inv(kind=vt.InventoryKind.PRESENT),
    )
    check(
        "J21",
        "byoc inventory: only job_not_found is absent",
        inv(byoc(s=NS(status="REFUSED", code="job_not_found")))
        == Inv(kind=vt.InventoryKind.ABSENT),
    )
    check(
        "J22",
        "byoc inventory: another refusal is unknown with its code",
        inv(byoc(s=NS(status="REFUSED", code="invalid_request")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="invalid_request"),
    )
    check(
        "J23",
        "byoc inventory: job_not_found under another status is unknown",
        inv(byoc(s=NS(status="BLOCKED", code="job_not_found")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="job_not_found"),
    )
    check(
        "J24",
        "byoc inventory: no code",
        inv(byoc(s=NS(status="BLOCKED")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="inventory_unreadable"),
    )
    check(
        "J25",
        "byoc inventory: status is exact",
        inv(byoc(s=NS(status=" status")))
        == Inv(kind=vt.InventoryKind.UNKNOWN, code="inventory_unreadable"),
    )
    check(
        "J26",
        "byoc: status is exact",
        term(byoc(NS(status=" blocked", code="c")))
        == T(kind=vt.OutcomeKind.BLOCKED, code="provider_error"),
    )


def part_l_review() -> None:
    # R1: the real provider, a lease of ANOTHER holder, and a store that blips on the pre-read
    with tempfile.TemporaryDirectory() as tmp:

        class Blip(Leases):
            def __init__(self) -> None:
                super().__init__(holder="holder-OTHER")
                self.gets = 0

            def get(self, lease_id):
                self.gets += 1
                if self.gets == 1:
                    raise lp.LeaseStoreRefused("lease_store_unavailable")
                return super().get(lease_id)

        leases = Blip()
        provider = lp.LocalNvidiaProvider(
            approved_paths=lp.ApprovedLocalPaths((tmp,)),
            work_dir=tmp,
            min_free_storage_bytes=1,
            object_store=None,
            lease_store=leases,
        )
        result, store, alerts, _ = go(
            request(provider="local_nvidia", holder_ref="holder-1"),
            vt.adapt_local_nvidia_provider(provider),
        )
        check(
            "L1",
            "an unreadable owner never releases another holder's lease",
            result.status == vt.REFUSED
            and result.code == "cleanup_owner_unverified"
            and leases.release_calls == 0
            and leases.row.state == "active"
            and store.written == [],
        )
        result, *_ = go(
            request(provider="local_nvidia", holder_ref="holder-1"),
            vt.adapt_local_nvidia_provider(provider),
        )
        check(
            "L2",
            "once readable, another holder's lease is still refused",
            result.code == "cleanup_owner_mismatch" and leases.release_calls == 0,
        )
    p = Provider([OK], [vt.Inventory(kind=vt.InventoryKind.ABSENT, holder_ref=None)])
    result, *_ = go(request(provider="local_nvidia", holder_ref="holder-1"), p)
    check(
        "L3",
        "a readable pre-read without the holder is a mismatch",
        result.code == "cleanup_owner_mismatch" and p.terminate_calls == 0,
    )
    p = Provider([OK], [RuntimeError("x")])
    result, *_ = go(request(provider="local_nvidia", holder_ref="holder-1"), p)
    check(
        "L4",
        "a raising pre-read is unverified",
        result.code == "cleanup_owner_unverified" and p.terminate_calls == 0,
    )

    # R2: every real BYOC Job state reads back as PRESENT
    class OneStatus:
        def __init__(self, status):
            self.status = status

        async def get_status(self, lease_id):
            return self.status

    for state in bp.JOB_STATES:
        st = bp.KubernetesJobStatus(
            provider="byoc_kubernetes",
            status="STATUS",
            lease_id=LEASE,
            job_name="j",
            job_uid="u",
            state=state,
            active=1,
            ready=0,
            succeeded=0,
            failed=0,
            start_time=None,
            completion_time=None,
            observed_at="t",
        )
        reading = run(vt.adapt_byoc_provider(OneStatus(st)).inventory(LEASE))
        check(
            f"L5-{state}",
            "a BYOC Job in any state is PRESENT",
            reading.kind is vt.InventoryKind.PRESENT,
        )


def part_k_survivors() -> None:
    for inv_, code in ((PRESENT, "inventory_present"), (UNKNOWN, "inventory_unreadable")):
        ev: list[Any] = []
        go(request(max_attempts=1), Provider([OK], [inv_]), events=ev)
        check(
            f"K0-{code}",
            "the read-back is named in the event",
            [(e["event"], e["code"]) for e in ev]
            == [("not_verified", code), ("reconciliation_required", "attempts_exhausted")],
        )
    mine = vt.Inventory(kind=vt.InventoryKind.PRESENT, holder_ref="Holder-A")
    p = Provider([OK], [mine, ABSENT])
    result, *_ = go(request(provider="local_nvidia", holder_ref="Holder-A"), p)
    check("K1", "an upper-case holder that matches itself is accepted", result.status == vt.CLEARED)
    cleared = vt.ReconciliationRecord(
        key=request().key(),
        organization_id="org-1",
        project_id="proj-1",
        job_id="job-1",
        lease_id=LEASE,
        provider="byoc_kubernetes",
        state=vt.CLEARED,
        attempts=2,
        last_code="verified_absent",
        pending_charges_open=False,
        request_id="req-0",
    )
    result, *_ = go(request(), Provider([OK], [ABSENT]), Store(prior=cleared))
    check(
        "K2",
        "a replay returns the stored record",
        result.record is cleared and result.attempts == 2 and result.code == "cleared",
    )
    for state in ("ACTIVE", " active", "Released", "released "):
        port = vt.adapt_local_nvidia_provider(
            type(
                "S",
                (),
                {
                    "get_status": lambda self, lid, st=state: _as(
                        type("R", (), {"status": "STATUS", "state": st, "holder_ref": "h"})()
                    )
                },
            )()
        )
        reading = run(port.inventory(LEASE))
        check(f"K3-{state!r}", "a lease state is exact", reading.kind is vt.InventoryKind.UNKNOWN)
    for bad in (None, "x", 5):
        p = Provider([OK], [vt.Inventory(kind=bad)])
        result, *_ = go(request(), p)
        check(
            f"K4-{bad!r}",
            "a non-enum inventory kind never clears",
            result.status == vt.RECONCILIATION_REQUIRED,
        )
        p = Provider([vt.TerminationOutcome(kind=bad, verified=True)], [ABSENT])
        result, *_ = go(request(), p)
        check(
            f"K5-{bad!r}",
            "a non-enum outcome kind never clears",
            result.status == vt.RECONCILIATION_REQUIRED and result.attempts == 3,
        )


async def _as(value):
    return value


def main() -> None:
    part_a_validation()
    part_b_write_ahead()
    part_c_verified_clearance()
    part_d_bounded_retry()
    part_e_unknown_is_not_success()
    part_f_replay()
    part_g_authority()
    part_h_real_providers()
    part_i_exactness()
    part_k_survivors()
    part_l_review()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
