# ruff: noqa: E501
"""FTF-1006-P3a-F2 -- the P3a-F1 advisories ADV-1 to ADV-3, and the grace-period bound (DB-free).

  ADV-1  `serving stop` and the ending `serving start` both unregister. When the gateway's delete is
         not confirmed, the binding is `unregistered` only if the gateway's model list was read and
         parsed and no longer holds the model (the real `model_listed`). A list that errors, cannot
         be reached or cannot be parsed is unknown: the binding stays `unregister_failed` (Law 17).
         A finish that loses the race to the other process reports what the row now says.
  ADV-2  `serving reconcile` claims a `registering` row (conditional, `failed` interrupted) before
         it touches the gateway; a registration that finished meanwhile wins and nothing is
         removed. A registration whose final finish loses to that claim removes its own model
         (verified) and answers FAILED interrupted, or, when the removal fails, FAILED residue with a
         `residue_remains` audit, so a row the reconcile already cleared is pending again.
  GRACE  RECONCILE_GRACE_S stays at least 300 s above the worst-case registration, computed from the
         gateway client's own timeouts (never a typed-in number).
  LOCK   the reconcile holds the binding row's lock from its gateway list to its audit, and a
         registration's `residue_remains` takes the same lock, so it always lands after the
         reconcile's `residue_cleared` (deterministic interleaving); a writer waits longer than
         any hold, the hold computed from the gateway client's timeout. (The SQL lock, its bounds
         and its timeouts are proven on PostgreSQL in the P3b LiteLLM suite, 5e.)
  ADV-3  a residue is retried only while pending: a cleared residue is never re-checked, so
         unregister and stop stop answering for it. (The store rule over real rows and another
         tenant's invisibility are proven on PostgreSQL in the P3b LiteLLM suite.)

Run: python3 tests/tasks/test_ftf_1006_p3a_f2.py
"""

from __future__ import annotations

import contextlib
import sys
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import test_ftf_1006_p3a as p3a  # noqa: E402
import test_ftf_1006_p3a_f1 as f1  # noqa: E402
from packages.litellm_client import gateway_model_registration as gmr  # noqa: E402
from workers.deploy import gateway_registration as gr  # noqa: E402

CRITERION = "FTF-1006-P3a-F2"
FAILURES: list[str] = []
KEY = "mk-" + "m" * 40
DEPLOYMENT = uuid.uuid4()


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


class Raced(Exception):
    """The store's lost-race refusal (`GatewayAliasBindingError("state_changed")` in production)."""

    def __init__(self, code: str = "state_changed") -> None:
        super().__init__(code)
        self.code = code


# -- ADV-1 ------------------------------------------------------------------------------------------


@dataclass
class Live:
    id: uuid.UUID
    connection_id: uuid.UUID
    gateway_model_id: str
    state: str = "registered"


@dataclass
class UnregisterStore:
    rows: list[Live]
    finished: list[tuple[uuid.UUID, dict[str, Any]]] = field(default_factory=list)
    race: dict[uuid.UUID, str] = field(default_factory=dict)  # id -> the state the other wrote
    raise_code: str | None = None

    def live(self, deployment_id: Any) -> list[Live]:
        return list(self.rows)

    def connection(self, connection_id: Any) -> f1.Connection:
        return f1.Connection()

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
        if self.raise_code is not None:
            raise Raced(self.raise_code)
        if binding_id in self.race:
            raise Raced()
        self.finished.append((binding_id, fields))

    def binding(self, deployment_id: Any, binding_id: uuid.UUID) -> Any:
        state = self.race.get(binding_id)
        return None if state is None else f1.Binding(binding_id, state=state)

    def residues(self, deployment_id: Any) -> list[uuid.UUID]:
        return []


def _unregister(store: UnregisterStore, delete: gmr.GatewayAnswer, listed: Any) -> list[Any]:
    asked: list[str] = []

    def gateway_listed(**kw: Any) -> bool | None:
        asked.append(kw["gateway_model_id"])
        return listed(**kw) if callable(listed) else listed

    outcomes = gr.unregister(
        store=store,  # type: ignore[arg-type]
        resolve=lambda ref: KEY,
        gateway_unregister=lambda **kw: delete,
        gateway_remove=lambda **kw: gmr.GatewayAnswer("unregistered"),
        gateway_listed=gateway_listed,
        deployment_id=DEPLOYMENT,
    )
    store.asked = asked  # type: ignore[attr-defined]
    return outcomes


def real_listed(*answers: Any) -> Any:
    """The production `model_listed` against a scripted gateway answering `answers`."""

    def listed(**kw: Any) -> bool | None:
        gateway = p3a.Gateway(*answers)
        gateway.pre_list = None
        with p3a.scripted(gateway):
            return gmr.model_listed(
                base_url="https://gw.example/",
                management_key=kw["management_key"],
                policy=p3a.POLICY,
                gateway_model_id=kw["gateway_model_id"],
            )

    return listed


def test_adv1() -> None:
    failed = gmr.GatewayAnswer("failed", "gateway_unregister_failed")
    row = Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")
    other = {"data": [{"model_name": "x", "model_info": {"id": "sovra-other"}}]}
    store = UnregisterStore([row])
    outcomes = _unregister(store, failed, real_listed((200, other)))
    check(
        "ADV-1: the delete not confirmed, the gateway's parsed list no longer holds the model -> UNREGISTERED, the row unregistered",
        outcomes == [gr.RegistrationOutcome("UNREGISTERED", None, str(row.id))]
        and store.finished == [(row.id, {"observed": "registered", "state": "unregistered"})],
    )
    for label, answer in (
        ("a 500", (500, {"data": []})),
        ("not JSON", (200, b"<html>")),
        ("not a list", (200, {"data": "x"})),
        ("an entry without model_info", (200, {"data": [{"model_name": "x"}]})),
        ("unreachable", gmr.OutboundGuardError("down")),
        ("dropped", gmr.HTTPException("x")),
        ("denied by policy", gmr.OutboundPolicyError("no")),
        ("still listed", (200, {"data": [{"model_name": "x", "model_info": {"id": "sovra-a"}}]})),
    ):
        store = UnregisterStore([Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")])
        outcomes = _unregister(store, failed, real_listed(answer))
        check(
            f"ADV-1: the delete not confirmed and the list {label} -> unknown or held: FAILED, the row unregister_failed, never unregistered (Law 17)",
            [o.status for o in outcomes] == ["FAILED"]
            and store.finished[0][1]["state"] == "unregister_failed"
            and store.finished[0][1]["failure_code"] == "gateway_unregister_failed",
        )
    store = UnregisterStore([Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")])
    _unregister(store, gmr.GatewayAnswer("unregistered"), lambda **kw: 1 / 0)
    check(
        "ADV-1: a confirmed delete is recorded without asking the list",
        store.asked == [] and store.finished[0][1]["state"] == "unregistered",  # type: ignore[attr-defined]
    )
    store = UnregisterStore([Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")])
    _unregister(store, gmr.GatewayAnswer("UNREGISTERED"), None)
    check(
        "ADV-1: a loose delete answer (not exactly unregistered) still needs the list, and an unknown list fails",
        store.finished[0][1]["state"] == "unregister_failed",
    )
    # The race itself: the other process finished the row first.
    won = Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")
    lost = Live(uuid.uuid4(), uuid.uuid4(), "sovra-b")
    store = UnregisterStore(
        [won, lost], race={won.id: "unregistered", lost.id: "unregister_failed"}
    )
    outcomes = _unregister(store, failed, False)
    check(
        "ADV-1: a finish that loses the race reports the row as the other process left it: unregistered -> UNREGISTERED, anything else -> FAILED binding_state_changed; no crash, every binding answered",
        outcomes
        == [
            gr.RegistrationOutcome("UNREGISTERED", None, str(won.id)),
            gr.RegistrationOutcome("FAILED", "binding_state_changed", str(lost.id)),
        ],
    )
    store = UnregisterStore(
        [Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")], raise_code="invalid_request"
    )
    try:
        _unregister(store, gmr.GatewayAnswer("unregistered"), None)
        check("ADV-1: any other store refusal is not swallowed as a race", False)
    except Raced as exc:
        check(
            "ADV-1: any other store refusal is not swallowed as a race",
            exc.code == "invalid_request",
        )


# -- ADV-2 ------------------------------------------------------------------------------------------


@dataclass
class ClaimStore(f1.Store):
    """f1's reconcile store, recording the order of writes and gateway calls."""

    order: list[str] = field(default_factory=list)
    claim_lost: bool = False

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
        self.order.append("finish")
        if self.claim_lost:
            raise Raced()
        super().finish(binding_id, **fields)


def test_adv2_reconcile_claims_first() -> None:
    row = f1.Binding(uuid.uuid4())
    model = f"sovra-{row.id}"
    store = ClaimStore(row)
    gateway = f1.Gateway({model})
    calls = store.order

    def listed(**kw: Any) -> bool | None:
        calls.append("listed")
        return gateway.listed(**kw)

    def remove(**kw: Any) -> gmr.GatewayAnswer:
        calls.append("remove")
        return gateway.remove(**kw)

    outcome = gr.reconcile(
        store=store,
        resolve=lambda ref: KEY,
        gateway_remove=remove,
        gateway_listed=listed,
        deployment_id=DEPLOYMENT,
        binding_id=row.id,
    )
    check(
        "ADV-2: reconcile claims the row (interrupted) BEFORE any gateway call, then removes the model: RECONCILED",
        outcome == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(row.id))
        and calls == ["finish", "listed", "remove"]
        and store.finished[0][1]
        == {"observed": "registering", "state": "failed", "failure_code": gr.INTERRUPTED}
        and model not in gateway.ids,
    )
    row = f1.Binding(uuid.uuid4())
    model = f"sovra-{row.id}"
    store = ClaimStore(row, claim_lost=True)
    gateway = f1.Gateway({model})
    outcome = gr.reconcile(
        store=store,
        resolve=lambda ref: KEY,
        gateway_remove=gateway.remove,
        gateway_listed=gateway.listed,
        deployment_id=DEPLOYMENT,
        binding_id=row.id,
    )
    check(
        "ADV-2: a registration that finished meanwhile wins the claim: BLOCKED binding_not_pending, no gateway call, its model kept",
        outcome == gr.RegistrationOutcome("BLOCKED", "binding_not_pending", str(row.id))
        and gateway.log == []
        and model in gateway.ids,
    )


@dataclass
class RegisterStore:
    final_lost: bool = False
    refuse_lost: bool = False
    tool_calls_value: str = gr.NOT_SERVED
    finished: list[dict[str, Any]] = field(default_factory=list)
    audits: list[tuple[uuid.UUID, str]] = field(default_factory=list)

    def deployment(self, project_id: Any, deployment_id: Any) -> Any:
        return _deployment()

    def audit(self, binding_id: uuid.UUID, action: str) -> None:
        self.audits.append((binding_id, action))

    @contextlib.contextmanager
    def locked(self, binding_id: uuid.UUID, *, wait_s: float, hold_s: float) -> Iterator[Any]:
        pending: list[str] = []
        yield SimpleNamespace(audit=pending.append)
        for action in pending:
            self.audit(binding_id, action)

    def connection(self, connection_id: Any) -> Any:
        return _connection()

    def tool_calls(self, project_id: Any, model_version_id: Any) -> str:
        return self.tool_calls_value

    def begin(self, **fields: Any) -> uuid.UUID:
        return BINDING

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
        if fields["state"] == "registered" and self.final_lost:
            raise Raced()
        if fields["state"] != "registered" and self.refuse_lost:
            raise Raced()
        self.finished.append(fields)


BINDING = uuid.uuid4()


def _deployment() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        state="ready",
        serving_provider=gr.LOCAL_PROVIDER,
        engine_key_ref="openbao://kv/e/key",
        endpoint="10.0.0.5:8100",
        model_version_id=uuid.uuid4(),
    )


def _connection() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        status="active", base_url="https://gw.example", management_secret_ref="openbao://kv/m/key"
    )


def _register(store: RegisterStore, remove_state: str = "unregistered", **over: Any) -> Any:
    removed: list[str] = []

    def remove(**kw: Any) -> gmr.GatewayAnswer:
        removed.append(kw["gateway_model_id"])
        return gmr.GatewayAnswer(remove_state)

    args: dict[str, Any] = {
        "store": store,
        "resolve": lambda ref: KEY,
        "detect": lambda base, ref: "management_capable",
        "gateway_register": lambda **kw: gmr.GatewayAnswer("registered"),
        "gateway_probe": lambda *a: None,
        "gateway_remove": remove,
        "engine_models": lambda endpoint, key: "served-model",
        "project_id": uuid.uuid4(),
        "deployment_id": DEPLOYMENT,
        "connection_id": uuid.uuid4(),
        "alias": "support-agent",
    }
    args.update(over)
    return gr.register(**args), removed


def test_adv2_register_backs_out() -> None:
    model = f"sovra-{BINDING}"
    outcome, removed = _register(RegisterStore())
    check(
        "ADV-2 baseline: an uncontested registration is REGISTERED and removes nothing",
        outcome.status == "REGISTERED" and removed == [],
    )
    outcome, removed = _register(RegisterStore(final_lost=True))
    check(
        "ADV-2: a registration whose final finish loses to a reconcile claim removes its own model (verified) and answers FAILED interrupted",
        outcome
        == gr.RegistrationOutcome("FAILED", gr.INTERRUPTED, str(BINDING), "support-agent", model)
        and removed == [model],
    )
    store = RegisterStore(final_lost=True)
    outcome, removed = _register(store, remove_state="failed")
    check(
        "ADV-2: ... and when its model cannot be shown gone it answers FAILED gateway_model_residue and audits residue_remains (the row stays pending)",
        outcome.status == "FAILED"
        and outcome.code == gr.MODEL_RESIDUE
        and removed == [model]
        and store.audits == [(BINDING, gr.RESIDUE_REMAINS)],
    )
    store = RegisterStore(final_lost=True)
    _register(store)
    check(
        "ADV-2: a lost finish whose removal is verified writes no residue audit",
        store.audits == [],
    )
    outcome, _ = _register(
        RegisterStore(refuse_lost=True),
        gateway_register=lambda **kw: gmr.GatewayAnswer("failed", "gateway_registration_failed"),
    )
    check(
        "ADV-2: a refusal whose finish loses to a reconcile claim answers FAILED interrupted, no crash",
        outcome.status == "FAILED" and outcome.code == gr.INTERRUPTED,
    )

    class Down(RegisterStore):
        def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
            raise Raced("store_unavailable")

    try:
        _register(Down())
        check("ADV-2: a store failure at the final finish is not taken for a lost race", False)
    except Raced as exc:
        check(
            "ADV-2: a store failure at the final finish is not taken for a lost race",
            exc.code == "store_unavailable",
        )


# -- GRACE ------------------------------------------------------------------------------------------


def test_grace_bound() -> None:
    worst = gr.worst_case_register_s()
    expected = (
        gr.REGISTER_PROBE_REQUESTS * gmr.PROBE_TIMEOUT_S + gr.REGISTER_OTHER_CALLS * gmr._TIMEOUT_S
    )
    check(
        f"GRACE: the worst-case registration is computed from the gateway client's timeouts ({worst} s)",
        worst == expected and gr.REGISTER_PROBE_REQUESTS >= 3 and gr.REGISTER_OTHER_CALLS >= 8,
    )
    check(
        f"GRACE: RECONCILE_GRACE_S - worst case >= 300 s ({gr.RECONCILE_GRACE_S} - {worst})",
        gr.RECONCILE_GRACE_S - worst >= 300,
    )
    import test_ftf_1006_p3b as p3b

    chat = p3b.Chat()
    report = p3b.probe(chat)
    check(
        "GRACE: REGISTER_PROBE_REQUESTS is the number of requests the real tool-call check sends to a gateway that answers every step",
        report.ok is True and len(chat.requests) == gr.REGISTER_PROBE_REQUESTS,
    )


# -- ADV-3 ------------------------------------------------------------------------------------------


def test_adv3_cleared_not_rechecked() -> None:
    row = f1.Binding(uuid.uuid4(), state="failed", failure_code=gr.MODEL_RESIDUE, age_s=0.0)
    model = f"sovra-{row.id}"
    row.gateway_model_id = model
    store, gateway = f1.Store(row), f1.Gateway({model})
    first = f1.run(store, gateway)
    gateway.log.clear()
    gateway.list_readable = False  # a later outage must not resurrect the residue
    second = f1.run(store, gateway)
    check(
        "ADV-3: once CLEARED (residue_cleared audited), the residue is no longer pending: a later run is CLEARED with no gateway call even when the list cannot be read, and no residue_remains is added",
        first.status == "CLEARED"
        and second == first
        and gateway.log == []
        and store.audits == [(row.id, gr.RESIDUE_CLEARED)]
        and store.residues(DEPLOYMENT) == [],
    )
    gone = f1.Binding(uuid.uuid4(), state="failed", failure_code=gr.MODEL_RESIDUE, age_s=0.0)
    store, gateway = f1.Store(gone), f1.Gateway(set())
    outcome = f1.run(store, gateway)
    check(
        "ADV-3: a residue already gone from the gateway is CLEARED with a residue_cleared audit (no delete), so it too stops being retried",
        outcome.status == "CLEARED"
        and [k for k, _ in gateway.log] == ["listed"]
        and store.audits == [(gone.id, gr.RESIDUE_CLEARED)]
        and store.residues(DEPLOYMENT) == [],
    )
    cleared = f1.Binding(uuid.uuid4(), state="failed", failure_code=gr.INTERRUPTED, age_s=0.0)
    store, gateway = f1.Store(cleared), f1.Gateway({f"sovra-{cleared.id}"})
    store.audits.append((cleared.id, gr.RESIDUE_CLEARED))
    check(
        "ADV-3: an interrupted row already cleared (residue_cleared) is RECONCILED, nothing touched",
        f1.run(store, gateway)
        == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(cleared.id))
        and gateway.log == [],
    )
    for latest in (None, gr.RESIDUE_REMAINS):
        interrupted = f1.Binding(
            uuid.uuid4(), state="failed", failure_code=gr.INTERRUPTED, age_s=0.0
        )
        model = f"sovra-{interrupted.id}"
        store, gateway = f1.Store(interrupted), f1.Gateway({model})
        if latest is not None:
            store.audits.append((interrupted.id, latest))
        check(
            f"ADV-3: an interrupted row with no residue_cleared (latest residue audit {latest}) is pending",
            store.residues(DEPLOYMENT) == [interrupted.id],
        )
        outcome = f1.run(store, gateway)
        check(
            f"ADV-3: ... and is retried: its model removed, RECONCILED, residue_cleared recorded (latest {latest})",
            outcome == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(interrupted.id))
            and model not in gateway.ids
            and store.audits[-1] == (interrupted.id, gr.RESIDUE_CLEARED)
            and store.residues(DEPLOYMENT) == [],
        )


def test_claim_then_failure_is_retried() -> None:
    """Pre-review round 1 (blocking): a reconcile that claims the row and then fails before it
    shows the model gone (a store, secret or gateway error, or the process killed) must leave the
    row pending, so the next run retries the gateway instead of answering RECONCILED (Law 17)."""

    class Flaky(f1.Store):
        failures = 1

        def connection(self, connection_id: Any) -> f1.Connection:
            if Flaky.failures:
                Flaky.failures -= 1
                raise RuntimeError("store_unavailable")
            return super().connection(connection_id)

    row = f1.Binding(uuid.uuid4())
    model = f"sovra-{row.id}"
    store, gateway = Flaky(row), f1.Gateway({model})
    try:
        f1.run(store, gateway)
        check("claim then failure: the first reconcile fails after its claim", False)
    except RuntimeError:
        check(
            "claim then failure: the first reconcile fails after its claim (row claimed interrupted, model still in the gateway)",
            row.state == "failed" and row.failure_code == gr.INTERRUPTED and model in gateway.ids,
        )
    check(
        "claim then failure: the claimed row is pending (no residue_cleared yet)",
        store.residues(DEPLOYMENT) == [row.id],
    )
    second = f1.run(store, gateway)
    check(
        "claim then failure: the next reconcile retries the gateway: the model is removed, RECONCILED, residue_cleared",
        second == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(row.id))
        and model not in gateway.ids
        and store.audits == [(row.id, gr.RESIDUE_CLEARED)],
    )
    # the same when the residue audit itself cannot be written, or the list raises
    for label in ("audit write fails", "list raises"):
        row = f1.Binding(uuid.uuid4())
        model = f"sovra-{row.id}"

        @dataclass
        class Broken(f1.Store):
            fail_audit: bool = False

            def audit(self, binding_id: uuid.UUID, action: str) -> None:
                if self.fail_audit and action == gr.RESIDUE_REMAINS:
                    raise RuntimeError("store_unavailable")
                super().audit(binding_id, action)

        broken = Broken(row, fail_audit=label == "audit write fails")
        gateway = f1.Gateway({model}, delete_works=False)
        listed = gateway.listed
        if label == "list raises":
            gateway.listed = lambda **kw: (_ for _ in ()).throw(ValueError("boom"))  # type: ignore[method-assign]
        try:
            f1.run(broken, gateway)
        except (RuntimeError, ValueError):
            pass
        gateway.listed = listed  # type: ignore[method-assign]
        check(
            f"claim then failure ({label}): the claimed row stays pending, so unregister, stop and reconcile retry it",
            broken.residues(DEPLOYMENT) == [row.id],
        )


def test_register_lost_residue_keeps_code() -> None:
    store = RegisterStore(refuse_lost=True, tool_calls_value="served")
    outcome, removed = _register(
        store,
        remove_state="failed",
        gateway_probe=lambda *a: (_ for _ in ()).throw(RuntimeError("probe down")),
    )
    check(
        "a failed probe whose removal fails, then a finish lost to a reconcile claim: FAILED gateway_model_residue with the model id and residue_remains audited (the known residue is not dropped)",
        outcome.status == "FAILED"
        and outcome.code == gr.MODEL_RESIDUE
        and outcome.gateway_model_id == f"sovra-{BINDING}"
        and removed == [f"sovra-{BINDING}"]
        and store.audits == [(BINDING, gr.RESIDUE_REMAINS)],
    )


def test_stalled_register_after_cleared_claim() -> None:
    """Pre-review round 2 advisory, fixed at the Control plane's ruling: a registration stalls past
    the grace period before its gateway write. A reconcile claims the row, lists the gateway (no
    model yet) and records `residue_cleared`. The registration then writes its model, loses its
    finish and cannot remove the model. Its `residue_remains` audit must make the row pending
    again, so the next reconcile removes the model instead of leaving a hidden residue (Law 17)."""
    model = f"sovra-{BINDING}"
    row = f1.Binding(BINDING)
    shared = f1.Store(row)
    gateway = f1.Gateway(set(), delete_works=False)
    first = f1.run(shared, gateway)
    check(
        "stalled register: the reconcile claims the row, sees no model, answers RECONCILED and records residue_cleared",
        first == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(BINDING))
        and shared.audits == [(BINDING, gr.RESIDUE_CLEARED)]
        and shared.residues(DEPLOYMENT) == [],
    )

    @dataclass
    class Late(RegisterStore):
        def audit(self, binding_id: uuid.UUID, action: str) -> None:
            shared.audit(binding_id, action)

    def write(**kw: Any) -> gmr.GatewayAnswer:
        gateway.ids.add(kw["gateway_model_id"])
        return gmr.GatewayAnswer("registered")

    outcome, _ = _register(
        Late(final_lost=True),
        gateway_register=write,
        gateway_remove=gateway.remove,
    )
    check(
        "stalled register: the late registration writes its model, loses its finish, cannot remove it: FAILED gateway_model_residue, model still listed",
        outcome.status == "FAILED" and outcome.code == gr.MODEL_RESIDUE and model in gateway.ids,
    )
    check(
        "stalled register: residue_remains follows residue_cleared, so the binding is pending again (residue_bindings returns it)",
        shared.audits[-1] == (BINDING, gr.RESIDUE_REMAINS)
        and shared.residues(DEPLOYMENT) == [BINDING],
    )
    gateway.delete_works = True
    again = f1.run(shared, gateway)
    check(
        "stalled register: the next reconcile retries it: the model is removed, RECONCILED, residue_cleared",
        again == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(BINDING))
        and model not in gateway.ids
        and shared.audits[-1] == (BINDING, gr.RESIDUE_CLEARED)
        and shared.residues(DEPLOYMENT) == [],
    )


class LockedStore(f1.Store):
    """`f1.Store` whose row lock is a real lock: `locked` blocks while another holder has it, and
    its audits commit when the block ends (the SQL store's `SELECT ... FOR UPDATE`)."""

    row_lock = threading.Lock()
    waiting = threading.Event()

    @contextlib.contextmanager
    def locked(self, binding_id: uuid.UUID, *, wait_s: float, hold_s: float) -> Iterator[Any]:
        self.locks.append((binding_id, wait_s, hold_s))
        if not self.row_lock.acquire(blocking=False):
            LockedStore.waiting.set()
            if not self.row_lock.acquire(timeout=10):
                raise RuntimeError("lock_timeout")
        try:
            pending: list[str] = []
            yield SimpleNamespace(audit=pending.append)
            for action in pending:
                self.audit(binding_id, action)
        finally:
            self.row_lock.release()


def test_row_lock_orders_the_audits() -> None:
    """Control-plane ruling: the reconcile holds the row lock from its gateway list to its audit,
    and a registration's `residue_remains` takes the same lock first. Deterministic: the reconcile
    is paused right after its list (no model yet); the late registration writes its model, loses
    its finish, cannot remove the model and asks for the lock. It waits, then lands after the
    reconcile's `residue_cleared`, so the binding is pending and the next reconcile removes it."""
    model = f"sovra-{BINDING}"
    row = f1.Binding(BINDING)
    shared = LockedStore(row)
    LockedStore.waiting.clear()
    gateway = f1.Gateway(set(), delete_works=False)
    listed, go = threading.Event(), threading.Event()
    plain = gateway.listed

    def paused(**kw: Any) -> bool | None:
        answer = plain(**kw)
        listed.set()
        go.wait(10)
        return answer

    gateway.listed = paused  # type: ignore[method-assign]
    results: dict[str, Any] = {}

    def reconciling() -> None:
        results["reconcile"] = f1.run(shared, gateway)

    @dataclass
    class Late(RegisterStore):
        @contextlib.contextmanager
        def locked(self, binding_id: uuid.UUID, *, wait_s: float, hold_s: float) -> Iterator[Any]:
            with shared.locked(binding_id, wait_s=wait_s, hold_s=hold_s) as held:
                yield held

        def audit(self, binding_id: uuid.UUID, action: str) -> None:
            shared.audit(binding_id, action)

    def write(**kw: Any) -> gmr.GatewayAnswer:
        gateway.ids.add(kw["gateway_model_id"])
        return gmr.GatewayAnswer("registered")

    def registering() -> None:
        results["register"] = _register(
            Late(final_lost=True), gateway_register=write, gateway_remove=gateway.remove
        )[0]

    first = threading.Thread(target=reconciling)
    first.start()
    check(
        "row lock: the reconcile is paused between its gateway list and its audit", listed.wait(10)
    )
    second = threading.Thread(target=registering)
    second.start()
    waited = LockedStore.waiting.wait(5)
    check(
        "row lock: the late registration's residue_remains waits for the lock (nothing audited yet, its model written)",
        waited and second.is_alive() and shared.audits == [] and model in gateway.ids,
    )
    go.set()
    first.join(10)
    second.join(10)
    gateway.listed = plain  # type: ignore[method-assign]
    check(
        "row lock: the reconcile's residue_cleared lands first, the registration's residue_remains after it",
        shared.audits == [(BINDING, gr.RESIDUE_CLEARED), (BINDING, gr.RESIDUE_REMAINS)],
    )
    check(
        "row lock: the registration answers FAILED gateway_model_residue and the binding is pending (residue_bindings returns it)",
        results.get("register") is not None
        and results["register"].code == gr.MODEL_RESIDUE
        and shared.residues(DEPLOYMENT) == [BINDING],
    )
    gateway.delete_works = True
    again = f1.run(shared, gateway)
    check(
        "row lock: the next reconcile removes the model: RECONCILED, residue_cleared, nothing pending",
        again == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(BINDING))
        and model not in gateway.ids
        and shared.residues(DEPLOYMENT) == [],
    )


def test_lock_bounds() -> None:
    """The lock's waits are bounded and ordered: a writer waits longer than any holder may hold the
    row, and the hold covers the holder's gateway calls, from the gateway client's own timeout."""
    hold, wait = gr.reconcile_hold_s(), gr.lock_wait_s()
    check(
        f"lock bounds: the hold ({hold} s) covers the reconcile's {gr.RECONCILE_GATEWAY_CALLS} gateway calls at the client's {gmr._TIMEOUT_S} s each, plus margin",
        hold == gr.RECONCILE_GATEWAY_CALLS * gmr._TIMEOUT_S + gr.HOLD_MARGIN_S
        and gr.HOLD_MARGIN_S > 0,
    )
    check(f"lock bounds: a writer waits ({wait} s) longer than any hold ({hold} s)", wait > hold)
    saved = gmr._TIMEOUT_S
    try:
        gmr._TIMEOUT_S = 40.0  # type: ignore[misc]
        follows = gr.reconcile_hold_s() == 3 * 40.0 + gr.HOLD_MARGIN_S
        follows = follows and gr.lock_wait_s() > gr.reconcile_hold_s()
    finally:
        gmr._TIMEOUT_S = saved  # type: ignore[misc]
    check(
        "lock bounds: the hold follows the client's timeout when it changes (never a typed-in number)",
        follows,
    )
    row = f1.Binding(uuid.uuid4())
    store = f1.Store(row)
    f1.run(store, f1.Gateway({f"sovra-{row.id}"}))
    check(
        "lock bounds: the reconcile takes the row lock with those bounds",
        store.locks == [(row.id, wait, hold)],
    )
    late = RegisterStore(final_lost=True)
    locks: list[tuple[uuid.UUID, float, float]] = []

    @contextlib.contextmanager
    def taken(binding_id: uuid.UUID, *, wait_s: float, hold_s: float) -> Iterator[Any]:
        locks.append((binding_id, wait_s, hold_s))
        yield SimpleNamespace(audit=lambda action: late.audit(binding_id, action))

    late.locked = taken  # type: ignore[method-assign]
    _register(late, remove_state="failed")
    check(
        "lock bounds: the registration's residue_remains takes the same lock with the same bounds",
        locks == [(BINDING, wait, hold)] and late.audits == [(BINDING, gr.RESIDUE_REMAINS)],
    )
    # the lost refusal (a failed probe, a failed removal, the finish lost to a claim): its
    # residue_remains also goes through the held row, never the unlocked audit (pre-review B1)
    refusal = RegisterStore(refuse_lost=True, tool_calls_value="served")
    taken_locks: list[tuple[uuid.UUID, float, float]] = []
    through: list[str] = []

    @contextlib.contextmanager
    def held_row(binding_id: uuid.UUID, *, wait_s: float, hold_s: float) -> Iterator[Any]:
        taken_locks.append((binding_id, wait_s, hold_s))
        yield SimpleNamespace(audit=through.append)

    refusal.locked = held_row  # type: ignore[method-assign]
    outcome, _ = _register(
        refusal,
        remove_state="failed",
        gateway_probe=lambda *a: (_ for _ in ()).throw(RuntimeError("probe down")),
    )
    check(
        "lock bounds: the lost refusal's residue_remains is written through the held row (same lock, same bounds), never unlocked",
        outcome.code == gr.MODEL_RESIDUE
        and taken_locks == [(BINDING, wait, hold)]
        and through == [gr.RESIDUE_REMAINS]
        and refusal.audits == [],
    )


# Where the binding row lock is allowed: its definition, its one caller (the worker's SQL store),
# the registration module that asks for it, and the CLI that builds that store.
LOCK_DEFINED = "apps/api/app/serving/gateway_alias_binding_store.py"
LOCK_CALLER = "workers/deploy/gateway_registration_binding.py"
LOCK_ASKER = "workers/deploy/gateway_registration.py"
STORE_BUILDER = "workers/deploy/__main__.py"
# Product code the API process can load (directly or as a library), and everything else walked.
API_LOADED = ("apps/api/", "packages/")
WALKED = ("apps/api/app", "workers", "packages", "scripts", "tools")


def _deploy_module(name: str) -> bool:
    return name == "workers.deploy" or name.startswith("workers.deploy.")


def lock_paths(root: Path = ROOT, overlay: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Where the binding row lock can be reached from, by static scan of the product code
    (apps/api/app, workers, packages, scripts, tools; never tests). `overlay` adds or replaces
    files (relative path -> source) for the scan's own fault shapes.

    - `api_imports`: a module the API process loads (apps/api, packages) that imports
      `workers.deploy` in any form: `import workers.deploy...`, `from workers.deploy... import`,
      `from workers import deploy`, or `importlib.import_module(...)` / `__import__(...)` of a
      string naming it. A dynamic import of a computed name cannot be pinned statically.
    - `lock_binding`: any reference to `lock_binding` (a call, an alias import, a bare reference
      such as `functools.partial(lock_binding, ...)`, a module attribute) outside its definition.
    - `locked`: callers of `.locked(...)`. `store`: constructors of `SqlRegistrationStore`.
    - `raw_lock`: a row lock on the binding table outside `lock_binding`'s module: `FOR UPDATE`
      in a string, or `.with_for_update()`, in a file that names the binding table."""
    import ast

    sources: dict[str, str] = {}
    for top in WALKED:
        for path in sorted((root / top).rglob("*.py")):
            if {".venv", "tests", "node_modules", "__pycache__"} & set(path.parts):
                continue
            sources[str(path.relative_to(root))] = path.read_text(encoding="utf-8")
    sources.update(overlay or {})
    found: dict[str, list[str]] = {
        "api_imports": [],
        "lock_binding": [],
        "locked": [],
        "store": [],
        "raw_lock": [],
    }
    for rel, text in sources.items():
        tree = ast.parse(text, rel)
        api_loaded = rel.startswith(API_LOADED)
        names_table = "gateway_alias_binding" in text or "GatewayAliasBinding" in text
        # a bare string statement (a docstring or a comment-like string) runs nothing
        prose = {
            id(n.value)
            for n in ast.walk(tree)
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
        }
        for node in ast.walk(tree):
            if api_loaded:
                hit = False
                if isinstance(node, ast.Import):
                    hit = any(_deploy_module(a.name) for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    hit = _deploy_module(module) or (
                        module == "workers" and any(a.name == "deploy" for a in node.names)
                    )
                elif isinstance(node, ast.Call):
                    func = node.func
                    called = (
                        func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    )
                    hit = called in ("import_module", "__import__") and any(
                        isinstance(a, ast.Constant)
                        and isinstance(a.value, str)
                        and _deploy_module(a.value)
                        for a in node.args
                    )
                if hit:
                    found["api_imports"].append(rel)
            if rel != LOCK_DEFINED:
                if isinstance(node, ast.Name) and node.id == "lock_binding":
                    found["lock_binding"].append(rel)
                elif isinstance(node, ast.Attribute) and node.attr == "lock_binding":
                    found["lock_binding"].append(rel)
                elif isinstance(node, ast.alias) and node.name.split(".")[-1] == "lock_binding":
                    found["lock_binding"].append(rel)
                if names_table and (
                    (
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and id(node) not in prose
                        and "for update" in node.value.lower()
                    )
                    or (isinstance(node, ast.Attribute) and node.attr == "with_for_update")
                ):
                    found["raw_lock"].append(rel)
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name == "locked":
                    found["locked"].append(rel)
                elif name == "SqlRegistrationStore" or (
                    name == "from_environment"
                    and getattr(getattr(func, "value", None), "id", "") == "SqlRegistrationStore"
                ):
                    found["store"].append(rel)
    return {k: sorted(set(v)) for k, v in found.items()}


def test_lock_stays_off_the_api() -> None:
    """Control-plane check: the 60 s hold and 90 s wait are for the `workers.deploy` CLI (its own
    engine), never the API process (LOOP-2-T's 5 s bound for a pooled connection and a threadpool
    token). Pinned statically: nothing the API loads imports `workers.deploy`; the lock is taken
    only by the worker's SQL store, whose only constructor is the `workers.deploy` CLI; no other
    row lock on the binding table exists. (A dynamic import of a computed name is out of reach of
    a static scan.)"""
    paths = lock_paths()
    check(
        f"lock paths: nothing the API loads (apps/api, packages) imports workers.deploy ({paths['api_imports']})",
        paths["api_imports"] == [],
    )
    check(
        f"lock paths: lock_binding is referenced only by the worker's SQL store ({paths['lock_binding']})",
        paths["lock_binding"] == [LOCK_CALLER],
    )
    check(
        f"lock paths: the row lock is asked for only by the registration module ({paths['locked']})",
        paths["locked"] == [LOCK_ASKER],
    )
    check(
        f"lock paths: the SQL registration store is built only by the workers.deploy CLI ({paths['store']})",
        paths["store"] == [STORE_BUILDER],
    )
    check(
        f"lock paths: no other row lock on the binding table ({paths['raw_lock']})",
        paths["raw_lock"] == [],
    )
    # each shape the scan pins is caught (RED), one fault module per shape
    route = "apps/api/app/serving/lock_fault_route.py"
    shapes: dict[str, tuple[str, str, str]] = {
        "from workers import deploy": (route, "from workers import deploy\n", "api_imports"),
        "from workers import deploy as d": (
            route,
            "from workers import deploy as d\n",
            "api_imports",
        ),
        "import workers.deploy.gateway_registration as g": (
            route,
            "import workers.deploy.gateway_registration as g\n",
            "api_imports",
        ),
        "importlib.import_module": (
            route,
            "import importlib\nm = importlib.import_module('workers.deploy.gateway_registration')\n",
            "api_imports",
        ),
        "__import__": (route, "m = __import__('workers.deploy')\n", "api_imports"),
        "a library (packages/) importing workers.deploy": (
            "packages/lock_fault_lib.py",
            "from workers.deploy import gateway_registration\n",
            "api_imports",
        ),
        "lock_binding called": (
            route,
            "from app.serving.gateway_alias_binding_store import lock_binding\n"
            "def handler(s, c, b):\n    lock_binding(s, c, b, wait_ms=90000, hold_ms=60000)\n",
            "lock_binding",
        ),
        "lock_binding aliased": (
            route,
            "from app.serving.gateway_alias_binding_store import lock_binding as lb\n"
            "def handler(s, c, b):\n    lb(s, c, b, wait_ms=1, hold_ms=1)\n",
            "lock_binding",
        ),
        "lock_binding by reference (partial)": (
            route,
            "import functools\nfrom app.serving import gateway_alias_binding_store as g\n"
            "take = functools.partial(g.lock_binding, wait_ms=1, hold_ms=1)\n",
            "lock_binding",
        ),
        "lock_binding from packages/": (
            "packages/lock_fault_lib.py",
            "from app.serving.gateway_alias_binding_store import lock_binding\n",
            "lock_binding",
        ),
        "raw FOR UPDATE in scripts/": (
            "scripts/lock_fault_script.py",
            "from sqlalchemy import text\n"
            "Q = text('SELECT id FROM gateway_alias_bindings WHERE id = :i FOR UPDATE')\n",
            "raw_lock",
        ),
        "with_for_update in tools/": (
            "tools/lock_fault_tool.py",
            "from sqlalchemy import select\n"
            "from app.serving.gateway_alias_binding_store import GatewayAliasBinding\n"
            "Q = select(GatewayAliasBinding).with_for_update()\n",
            "raw_lock",
        ),
    }
    for label, (rel, source, key) in shapes.items():
        faulted = lock_paths(overlay={rel: source})
        check(f"lock paths: {label} is caught (RED) ({faulted[key]})", rel in faulted[key])


def test_exact_states_and_codes() -> None:
    """Mutation-gate survivors (#1428): every state and code is matched exactly, a store failure
    is never taken for a lost race, and a lost refusal keeps its probe's cause."""
    import dataclasses

    # unregister: a loose delete answer still asks the list, and the list decides
    store = UnregisterStore([Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")])
    _unregister(store, gmr.GatewayAnswer("UNREGISTERED"), False)
    check(
        "exact: a delete answer that is not exactly `unregistered` asks the list (gone -> unregistered)",
        store.asked == ["sovra-a"] and store.finished[0][1]["state"] == "unregistered",  # type: ignore[attr-defined]
    )
    # unregister's lost race: only an exact `unregistered` row is reported UNREGISTERED
    row = Live(uuid.uuid4(), uuid.uuid4(), "sovra-a")
    outcomes = _unregister(
        UnregisterStore([row], race={row.id: "UNREGISTERED"}),
        gmr.GatewayAnswer("failed", "gateway_unregister_failed"),
        False,
    )
    check(
        "exact: a lost race whose row is not exactly `unregistered` is FAILED binding_state_changed",
        outcomes == [gr.RegistrationOutcome("FAILED", "binding_state_changed", str(row.id))],
    )

    # register: a refusal whose finish fails for another reason raises (never taken as a race)
    class RefusalDown(RegisterStore):
        def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
            raise Raced("store_unavailable")

    try:
        _register(
            RefusalDown(),
            gateway_register=lambda **kw: gmr.GatewayAnswer(
                "failed", "gateway_registration_failed"
            ),
        )
        check("exact: a refusal's store failure is raised, not taken for a lost race", False)
    except Raced as exc:
        check(
            "exact: a refusal's store failure is raised, not taken for a lost race",
            exc.code == "store_unavailable",
        )
    # a gateway code that only resembles the residue code is not a residue
    loose_store = RegisterStore()
    outcome, _ = _register(
        loose_store,
        gateway_register=lambda **kw: gmr.GatewayAnswer("failed", "Gateway_Model_Residue "),
    )
    check(
        "exact: a code that only resembles gateway_model_residue keeps no gateway model id",
        outcome.gateway_model_id is None
        and "gateway_model_id" not in loose_store.finished[0]
        and loose_store.finished[0]["failure_code"] == "Gateway_Model_Residue ",
    )
    # ... and when its finish is lost to a claim, it is interrupted (no residue audit)
    lost_loose = RegisterStore(refuse_lost=True)
    outcome, _ = _register(
        lost_loose,
        gateway_register=lambda **kw: gmr.GatewayAnswer("failed", "Gateway_Model_Residue "),
    )
    check(
        "exact: a lost refusal whose code only resembles the residue code is interrupted, nothing audited",
        (outcome.code, outcome.gateway_model_id) == (gr.INTERRUPTED, None)
        and lost_loose.audits == [],
    )
    # a lost refusal keeps the failed probe's cause, residue or interrupted
    probe_down: dict[str, Any] = {
        "gateway_probe": lambda *a: (_ for _ in ()).throw(RuntimeError("down"))
    }
    residue, _ = _register(
        RegisterStore(refuse_lost=True, tool_calls_value="served"),
        remove_state="failed",
        **probe_down,
    )
    interrupted, _ = _register(
        RegisterStore(refuse_lost=True, tool_calls_value="served"), **probe_down
    )
    check(
        "exact: a lost refusal keeps the probe's cause (residue and interrupted)",
        (residue.code, residue.cause) == (gr.MODEL_RESIDUE, "tool_call_probe_error")
        and (interrupted.code, interrupted.cause) == (gr.INTERRUPTED, "tool_call_probe_error")
        and interrupted.gateway_model_id is None,
    )
    # a lost final finish: only an exact `unregistered` removal is shown gone
    outcome, _ = _register(
        RegisterStore(final_lost=True),
        gateway_remove=lambda **kw: gmr.GatewayAnswer("UNREGISTERED"),
    )
    check(
        "exact: a lost finish whose removal is not exactly `unregistered` is a residue",
        outcome.code == gr.MODEL_RESIDUE,
    )

    # reconcile: a failure code that only resembles a residue is not one
    loose = f1.Binding(uuid.uuid4(), state="failed", failure_code="GATEWAY_MODEL_RESIDUE")
    gateway = f1.Gateway({f"sovra-{loose.id}"})
    check(
        "exact: reconcile takes only exact residue codes as residues (else BLOCKED, nothing touched)",
        f1.run(f1.Store(loose), gateway)
        == gr.RegistrationOutcome("BLOCKED", "binding_not_pending", str(loose.id))
        and gateway.log == [],
    )

    # reconcile on a snapshot store (the SQL store's binding is a frozen copy): a claimed
    # `registering` row shown gone is RECONCILED (its snapshot has no failure code)
    class Snapshots(f1.Store):
        def binding(self, deployment_id: Any, binding_id: Any) -> f1.Binding | None:
            return None if self.row is None else dataclasses.replace(self.row)

    claimed = f1.Binding(uuid.uuid4())
    check(
        "exact: a claimed registering row read as a snapshot is RECONCILED once gone",
        f1.run(Snapshots(claimed), f1.Gateway({f"sovra-{claimed.id}"}))
        == gr.RegistrationOutcome("RECONCILED", gr.INTERRUPTED, str(claimed.id)),
    )

    # reconcile's claim: a store failure is raised, never taken for a lost race
    class ClaimDown(f1.Store):
        def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
            raise Raced("store_unavailable")

    try:
        f1.run(ClaimDown(f1.Binding(uuid.uuid4())), f1.Gateway(set()))
        check("exact: a claim's store failure is raised, not taken for a lost race", False)
    except Raced as exc:
        check(
            "exact: a claim's store failure is raised, not taken for a lost race",
            exc.code == "store_unavailable",
        )


def test_sql_lock() -> None:
    """The SQL side of the row lock, without a database (its behaviour on PostgreSQL is the P3b
    suite's 5e): the statements `lock_binding` runs, the residue audit query, and the SQL store's
    `locked` (its session, bounds, held audit and the timeout codes it maps)."""
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.exc import DBAPIError
    from workers.deploy import gateway_registration_binding as sql_store
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import StoreUnavailable

    from app.db.tenant_context import TenantContext
    from app.serving import gateway_alias_binding_store as binding_store

    # bound untyped: the test swaps module functions for recording doubles
    bs: Any = binding_store
    gb: Any = sql_store
    org, binding_id = uuid.uuid4(), uuid.uuid4()
    context = TenantContext(organization_id=org)

    class Result:
        def __init__(self, value: Any) -> None:
            self.value = value

        def scalar(self) -> Any:
            return self.value

    def render(statement: Any) -> str:
        return str(
            statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )

    saved = bs.execute_tenant_scoped
    for found in (binding_id, None):
        ran: list[tuple[Any, Any, Any]] = []

        def fake(
            session: Any,
            organization_id: Any,
            statement: Any,
            params: Any = None,
            ran: list[tuple[Any, Any, Any]] = ran,
            found: Any = found,
        ) -> Any:
            ran.append((organization_id, statement, params))
            return Result(found)

        bs.execute_tenant_scoped = fake
        refused = None
        try:
            bs.lock_binding("s", context, binding_id, wait_ms=90000, hold_ms=60000)
        except bs.GatewayAliasBindingError as exc:
            refused = exc.code
        finally:
            bs.execute_tenant_scoped = saved
        settings = [params for _o, _s, params in ran[:3]]
        lock_sql = render(ran[3][1]) if len(ran) == 4 else ""
        check(
            f"sql lock: the bounds are set transaction-locally, then this organization's row is locked by id (found={found is not None})",
            settings
            == [
                {"name": "lock_timeout", "value": "90000"},
                {"name": "statement_timeout", "value": "95000"},
                {"name": "idle_in_transaction_session_timeout", "value": "60000"},
            ]
            and all(o == org for o, _s, _p in ran)
            and f"gateway_alias_bindings.organization_id = '{org}'" in lock_sql
            and f"gateway_alias_bindings.id = '{binding_id}'" in lock_sql
            and "FOR UPDATE" in lock_sql
            and "lower(" not in lock_sql
            and refused == (None if found is not None else "not_found"),
        )

    # residue_bindings: the audit query reads this organization's audit rows for this binding
    audits: list[Any] = []

    class Rows(list):
        def scalar(self) -> Any:
            return None

    def fake_rows(session: Any, organization_id: Any, statement: Any) -> Any:
        audits.append(statement)
        return Rows([(binding_id, "gateway_model_residue")]) if len(audits) == 1 else Rows()

    bs.execute_tenant_scoped = fake_rows
    try:
        pending = bs.residue_bindings("s", context, DEPLOYMENT)
    finally:
        bs.execute_tenant_scoped = saved
    audit_sql = render(audits[1]) if len(audits) == 2 else ""
    check(
        "sql lock: the residue audit query reads this organization's gateway_alias_binding audit rows for this binding, latest first",
        pending == [binding_id]
        and f"audit_events.organization_id = '{org}'" in audit_sql
        and "audit_events.resource_type = 'gateway_alias_binding'" in audit_sql
        and f"audit_events.resource_id = '{binding_id}'" in audit_sql
        and "ORDER BY audit_events.created_at DESC" in audit_sql
        and "LIMIT 1" in audit_sql,
    )

    # SqlRegistrationStore.locked: one tenant session, the bounds in ms, audits through the hold
    calls: list[tuple[str, Any]] = []

    @contextlib.contextmanager
    def session_for(factory: Any, ctx: Any) -> Iterator[str]:
        calls.append(("session", ctx.organization_id))
        yield "session"

    def lock(session: Any, ctx: Any, bid: Any, *, wait_ms: int, hold_ms: int) -> None:
        calls.append(("lock", (session, ctx.organization_id, bid, wait_ms, hold_ms)))

    def audit(session: Any, ctx: Any, actor: Any, *, binding_id: Any, action: str) -> None:
        calls.append(("audit", (session, ctx.organization_id, binding_id, action)))

    saved_gb = (gb.tenant_scoped_session_for, gb.lock_binding, gb.audit_binding)
    gb.tenant_scoped_session_for, gb.lock_binding, gb.audit_binding = session_for, lock, audit
    store = gb.SqlRegistrationStore("factory", org, request_id="r")
    try:
        with store.locked(binding_id, wait_s=1.5, hold_s=2.0) as held:
            held.audit(gr.RESIDUE_REMAINS)
        mapped: dict[str, str] = {}
        for sqlstate in ("55P03", "57014", "25P03", "23505"):

            def failing(*a: Any, sqlstate: str = sqlstate, **kw: Any) -> None:
                orig = type("PgError", (Exception,), {"sqlstate": sqlstate})()
                raise DBAPIError("SELECT 1", {}, orig)

            gb.lock_binding = failing
            try:
                with store.locked(binding_id, wait_s=1, hold_s=1):
                    pass
                mapped[sqlstate] = "entered"
            except StoreUnavailable:
                mapped[sqlstate] = "store_unavailable"
            except DBAPIError:
                mapped[sqlstate] = "raised"
    finally:
        gb.tenant_scoped_session_for, gb.lock_binding, gb.audit_binding = saved_gb
    check(
        "sql lock: the SQL store locks in its tenant session with the bounds in ms and audits through the held row",
        calls
        == [
            ("session", org),
            ("lock", ("session", org, binding_id, 1500, 2000)),
            ("audit", ("session", org, binding_id, gr.RESIDUE_REMAINS)),
        ]
        + [("session", org)] * 4,
    )
    check(
        f"sql lock: the lock's own bounds (55P03, 57014, 25P03) are StoreUnavailable; any other database error is raised as is ({mapped})",
        mapped
        == {
            "55P03": "store_unavailable",
            "57014": "store_unavailable",
            "25P03": "store_unavailable",
            "23505": "raised",
        },
    )


def test_audit_stamp_and_pending_rule() -> None:
    """FTF-1006-P3a-F3. (1) A residue audit is stamped by the clock when it is written (after the
    row lock), never by its transaction's start: `audit_binding` sets `created_at` to
    `clock_timestamp()`. (2) The store's pending rule, without a database: a residue or
    interrupted binding is pending unless its latest residue audit is `residue_cleared` (no
    audit -> pending, `residue_remains` -> pending, `residue_cleared` -> not pending)."""
    from app.db.tenant_context import TenantContext
    from app.serving import gateway_alias_binding_store as binding_store
    from app.serving.serving_deployment_store import ServingDeploymentActor

    bs: Any = binding_store
    org, binding_id = uuid.uuid4(), uuid.uuid4()
    context = TenantContext(organization_id=org)

    class Capture:
        def __init__(self) -> None:
            self.added: list[Any] = []

        def add(self, obj: Any) -> None:
            self.added.append(obj)

    session = Capture()
    actor = ServingDeploymentActor(
        actor_type="worker", actor_id="gateway-registration", request_id="r"
    )
    bs.audit_binding(session, context, actor, binding_id=binding_id, action=gr.RESIDUE_REMAINS)
    stamp = session.added[0].created_at if session.added else None
    check(
        "stamp: a residue audit's created_at is clock_timestamp() (the write's clock, after the row lock), not the transaction's now()",
        len(session.added) == 1
        and getattr(stamp, "name", None) == "clock_timestamp"
        and session.added[0].action == gr.RESIDUE_REMAINS
        and session.added[0].resource_id == str(binding_id),
    )

    class Rows(list):
        def __init__(self, rows: list[Any], latest: str | None = None) -> None:
            super().__init__(rows)
            self.latest = latest

        def scalar(self) -> Any:
            return self.latest

    saved = bs.execute_tenant_scoped
    verdicts: dict[str, bool] = {}
    for latest in (None, gr.RESIDUE_REMAINS, gr.RESIDUE_CLEARED):
        calls: list[int] = []

        def fake(
            session: Any,
            organization_id: Any,
            statement: Any,
            calls: list[int] = calls,
            latest: str | None = latest,
        ) -> Any:
            calls.append(1)
            if len(calls) == 1:
                return Rows([(binding_id, "gateway_registration_interrupted")])
            return Rows([], latest)

        bs.execute_tenant_scoped = fake
        try:
            verdicts[str(latest)] = binding_id in bs.residue_bindings("s", context, DEPLOYMENT)
        finally:
            bs.execute_tenant_scoped = saved
    check(
        f"pending rule: no residue audit -> pending, residue_remains latest -> pending, residue_cleared latest -> not pending ({verdicts})",
        verdicts == {"None": True, gr.RESIDUE_REMAINS: True, gr.RESIDUE_CLEARED: False},
    )


def main() -> None:
    for fn in (
        test_adv1,
        test_adv2_reconcile_claims_first,
        test_adv2_register_backs_out,
        test_grace_bound,
        test_adv3_cleared_not_rechecked,
        test_claim_then_failure_is_retried,
        test_register_lost_residue_keeps_code,
        test_stalled_register_after_cleared_claim,
        test_row_lock_orders_the_audits,
        test_lock_bounds,
        test_lock_stays_off_the_api,
        test_exact_states_and_codes,
        test_sql_lock,
        test_audit_stamp_and_pending_rule,
    ):
        fn()
    if FAILURES:
        print(f"{CRITERION}: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print(f"{CRITERION}: all checks passed")


if __name__ == "__main__":
    main()
