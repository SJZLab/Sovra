#!/usr/bin/env python3
# mypy: disable-error-code="no-untyped-call,no-any-return,attr-defined,arg-type,union-attr,index,var-annotated,func-returns-value,assignment,misc,return-value"
# ruff: noqa: E501
"""FTF-1006-P3a-F1 negative-test proof: the follow-ups to FTF-1006-P3a.

No external service: the controller runs on FTF-1003-P2's own harness (the simulated GPU host, a
SQLite world, the stand-in engine as a real child process), the gateway and the store are fakes.

- A1: the deployment's OWN engine key is deleted exactly once, and the host key never, on every
  ending of `serving start` (the refusals after the key is minted, the engine exiting, the startup
  timing out, a stop -- `serving stop` signals the live controller) and on a stop that finds the controller gone
  (`controller_lost`). These were proven only by the real-OpenBao integration proof, which the
  mutation gate never runs;
- A2: `serving reconcile` (gateway_registration.reconcile): an interrupted `registering` binding
  past RECONCILE_GRACE_S is finished `failed gateway_registration_interrupted` once its gateway
  model is shown gone (or `gateway_model_residue` with the id when it is not); one inside the grace
  period is refused and untouched; a residue is retried (audit only) and never deleted twice; a
  second run on a finished binding changes nothing and gives the same answer;
- A2: `serving start` ending its own deployment unregisters it like a stop does;
- A2: F32, the management binding's reference is validated (never a raw key) on every edit.
"""

from __future__ import annotations

import contextlib
import io
import json
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

import collectors_guard  # noqa: E402  (FTF-TESTXMOD-F1)
import test_ftf_1003_p2 as t2  # noqa: E402
from packages.litellm_client import gateway_model_registration as gmr  # noqa: E402
from workers.deploy import __main__ as cli  # noqa: E402
from workers.deploy import gateway_registration as gr  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-1006-P3a-F1"


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


# -- A1: the per-deployment key is deleted on every ending --------------------------------------


def own_ref(deployment_id: str) -> str:
    head, _, name = t2.p1.SECRET_REF.rpartition("/")
    return f"{head}/deployments/{deployment_id}/{name}"


def deleted(case: Any) -> list[str]:
    return list(getattr(case.secret, "deleted", []))


def deleted_once(label: str, case: Any, deployment_id: str | None) -> None:
    got = deleted(case)
    if deployment_id is None:
        # a refusal before the deployment is recorded: exactly one key under deployments/, never
        # the host reference
        ok = (
            len(got) == 1
            and got[0] != t2.p1.SECRET_REF
            and got[0].startswith(t2.p1.SECRET_REF.rpartition("/")[0] + "/deployments/")
        )
    else:
        ok = got == [own_ref(deployment_id)]
    check(
        f"{label}: the deployment's own key is deleted exactly once, the host key never ({got})", ok
    )


def started(case: Any) -> str | None:
    if not case.wait_event("ready"):
        return None
    return str(case.events[0]["deployment"]["id"])


def key_deletion() -> None:
    fx = t2.p1.Fixture()
    try:
        with t2.sqlite_world() as (factory, _audit, gate):
            # a stop of a live deployment: `serving stop` signals the recorded controller, whose
            # SIGTERM/SIGINT handler is `request_stop` (a stop() from this process would signal
            # the proof itself)
            case = t2.Case(fx, gate, factory)
            thread = case.start_async()
            deployment = started(case)
            check("signal stop: the deployment reaches ready", deployment is not None)
            check("signal stop: nothing is deleted while it serves", deleted(case) == [])
            case.controller.request_stop()
            thread.join(30)
            check(f"signal stop: start returns ({case.result.status})", not thread.is_alive())
            deleted_once("signal stop", case, deployment)

            # the engine exits on its own, and a startup that never reaches ready
            for mode, code in (("exit", "engine_exited"), ("never_ready", "startup_timeout")):
                case, result = t2.run_mode(fx, gate, factory, mode, startup=1.0)
                deployment = str(result.deployment.id) if result.deployment else None
                check(
                    f"{mode}: start ends FAILED {code} ({result.status} {result.code})",
                    result.code == code and deployment is not None,
                )
                deleted_once(mode, case, deployment)

            # refusals after the key was minted, before anything launched
            case = t2.Case(fx, gate, factory, secret=t2.Secret(""))
            result = case.start_bounded("support-prod")
            check(
                f"empty key: BLOCKED secret_unavailable ({result.code})",
                result.code == "secret_unavailable",
            )
            deleted_once("empty key", case, None)
            for which in ("health_port", "port"):
                case = t2.Case(fx, gate, factory)
                with socket.socket() as held:
                    held.bind(("127.0.0.1", getattr(case.settings, which)))
                    held.listen()
                    result = case.start_bounded("support-prod")
                expected = (
                    "health_port_unavailable"
                    if which == "health_port"
                    else "serving_port_unavailable"
                )
                check(
                    f"{which} in use: REFUSED {expected} ({result.code})", result.code == expected
                )
                deleted_once(f"{which} in use", case, None)

            # a stop that finds the controller gone: controller_lost deletes the recorded key
            case = t2.Case(fx, gate, factory)
            deployment_id = uuid.uuid4()
            row = case.store.create(
                **t2.fields(
                    serving_config_sha256=t2.CONFIG_SHA,
                    weights_digest=gate.version.weights_digest,
                    endpoint=f"127.0.0.1:{case.port}",
                    health_endpoint=f"127.0.0.1:{case.health_port}",
                    provider_ref=t2.t803.LEASE_A,
                    deployment_key="lost",
                    deployment_id=deployment_id,
                    engine_key_ref=own_ref(str(deployment_id)),
                )
            )
            orphan = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
            )
            (case.run_dir / f"{row.id}.json").write_text(
                json.dumps(
                    {
                        "deployment_id": row.id,
                        "lease_id": t2.t803.LEASE_A,
                        "controller_pid": 1,
                        "controller_start_time": -1,
                        "engine_pid": orphan.pid,
                        "engine_start_time": vc.process_start_time(orphan.pid),
                    }
                )
            )
            case.leases.get_result = t2.t803.lease_row()
            result = case.controller.stop(t2.PROJECT, uuid.UUID(row.id))
            orphan.wait(10)
            check(
                f"controller_lost: FAILED controller_lost ({result.status} {result.code})",
                result.code == "controller_lost",
            )
            deleted_once("controller_lost", case, row.id)
    finally:
        fx.close()


# -- A2: serving reconcile ------------------------------------------------------------------------


@dataclass
class Binding:
    id: uuid.UUID
    connection_id: str = "c1"
    gateway_model_id: str | None = None
    state: str = "registering"
    failure_code: str | None = None
    age_s: float = gr.RECONCILE_GRACE_S + 1


@dataclass
class Connection:
    base_url: str = "https://gw.example"
    management_secret_ref: str | None = "openbao://kv/m/key"


@dataclass
class Store:
    row: Binding | None
    connection_row: Connection = field(default_factory=Connection)
    finished: list[tuple[uuid.UUID, dict[str, Any]]] = field(default_factory=list)
    audits: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    asked: list[tuple[Any, Any]] = field(default_factory=list)
    locks: list[tuple[uuid.UUID, float, float]] = field(default_factory=list)

    def binding(self, deployment_id: Any, binding_id: Any) -> Binding | None:
        self.asked.append((deployment_id, binding_id))
        return self.row

    def connection(self, connection_id: Any) -> Connection:
        return self.connection_row

    def finish(self, binding_id: uuid.UUID, **fields: Any) -> None:
        self.finished.append((binding_id, fields))
        # the recorded state, as the database would now return it
        assert self.row is not None
        self.row.state = fields["state"]
        self.row.failure_code = fields.get("failure_code")
        if fields.get("gateway_model_id"):
            self.row.gateway_model_id = fields["gateway_model_id"]

    def audit(self, binding_id: uuid.UUID, action: str) -> None:
        self.audits.append((binding_id, action))

    @contextlib.contextmanager
    def locked(self, binding_id: uuid.UUID, *, wait_s: float, hold_s: float) -> Iterator[Any]:
        """FTF-1006-P3a-F2: the row lock; audits written through it commit when the block ends
        cleanly, and none on an error (the transaction rolls back)."""
        self.locks.append((binding_id, wait_s, hold_s))
        pending: list[str] = []
        yield SimpleNamespace(audit=pending.append)
        for action in pending:
            self.audit(binding_id, action)

    def residues(self, deployment_id: Any) -> list[uuid.UUID]:
        """The store's rule (FTF-1006-P3a-F2, ADV-3), over this fake's audit rows."""
        row = self.row
        if row is None or row.state != "failed":
            return []
        latest = next(
            (a for b, a in reversed(self.audits) if b == row.id and a in gr_audit_only()), None
        )
        if row.failure_code in (gr.MODEL_RESIDUE, gr.INTERRUPTED):
            return [] if latest == gr.RESIDUE_CLEARED else [row.id]
        return []


def gr_audit_only() -> tuple[str, str]:
    return (gr.RESIDUE_CLEARED, gr.RESIDUE_REMAINS)


@dataclass
class Gateway:
    """The gateway's model list (ids) and what a delete does."""

    ids: set[str]
    delete_works: bool = True
    list_readable: bool = True
    log: list[tuple[str, Any]] = field(default_factory=list)

    def listed(self, **kw: Any) -> bool | None:
        self.log.append(("listed", kw))
        return (kw["gateway_model_id"] in self.ids) if self.list_readable else None

    def remove(self, **kw: Any) -> gmr.GatewayAnswer:
        self.log.append(("remove", kw))
        if self.delete_works:
            self.ids.discard(kw["gateway_model_id"])
            return gmr.GatewayAnswer("unregistered")
        return gmr.GatewayAnswer("failed", "gateway_model_residue")


KEY = "mk-" + "m" * 40
DEPLOYMENT = uuid.uuid4()


def run(store: Store, gateway: Gateway, resolve: Any = None) -> gr.RegistrationOutcome:
    return gr.reconcile(
        store=store,
        resolve=resolve or (lambda ref: KEY),
        gateway_remove=gateway.remove,
        gateway_listed=gateway.listed,
        deployment_id=DEPLOYMENT,
        binding_id=store.row.id if store.row else uuid.uuid4(),
    )


def test_reconcile_grace() -> None:
    check(
        "the grace period is pinned: 900 s (a registration's longest path is far inside it)",
        gr.RECONCILE_GRACE_S == 900.0,
    )
    for age in (0.0, 1.0, gr.RECONCILE_GRACE_S - 0.001):
        row = Binding(uuid.uuid4(), age_s=age)
        model = f"sovra-{row.id}"
        store, gateway = Store(row), Gateway({model})
        outcome = run(store, gateway)
        check(
            f"a registering binding {age} s old (inside the grace period) is refused binding_within_grace, untouched, no gateway call",
            outcome == gr.RegistrationOutcome("BLOCKED", "binding_within_grace", str(row.id))
            and store.finished == []
            and store.audits == []
            and gateway.log == []
            and model in gateway.ids,
        )
    row = Binding(uuid.uuid4(), age_s=gr.RECONCILE_GRACE_S)
    store, gateway = Store(row), Gateway(set())
    check(
        "exactly at the grace period the binding is reconciled",
        run(store, gateway).status == "RECONCILED",
    )


def test_reconcile_interrupted() -> None:
    row = Binding(uuid.uuid4())
    model = f"sovra-{row.id}"
    store, gateway = Store(row), Gateway({model, "other"})
    first = run(store, gateway)
    check(
        "an interrupted registration whose model the gateway still lists: the model is removed (verified), RECONCILED gateway_registration_interrupted",
        first
        == gr.RegistrationOutcome("RECONCILED", "gateway_registration_interrupted", str(row.id))
        and first.ok
        and [k for k, _ in gateway.log] == ["listed", "remove"]
        and gateway.log[1][1]
        == {"base_url": "https://gw.example", "management_key": KEY, "gateway_model_id": model}
        and gateway.ids == {"other"},
    )
    check(
        "the binding is finished failed gateway_registration_interrupted from registering, without a model id",
        store.finished
        == [
            (
                row.id,
                {
                    "observed": "registering",
                    "state": "failed",
                    "failure_code": "gateway_registration_interrupted",
                },
            )
        ],
    )
    gateway.log.clear()
    second = run(store, gateway)
    check(
        "a second run on the finished binding: the same answer, nothing touched (no gateway call, no write); the first run recorded residue_cleared once (F2)",
        second == first
        and gateway.log == []
        and len(store.finished) == 1
        and store.audits == [(row.id, gr.RESIDUE_CLEARED)],
    )
    row = Binding(uuid.uuid4())
    store, gateway = Store(row), Gateway({"other"})
    outcome = run(store, gateway)
    check(
        "an interrupted registration that never reached the gateway: nothing deleted, RECONCILED interrupted",
        outcome.status == "RECONCILED"
        and [k for k, _ in gateway.log] == ["listed"]
        and store.finished[-1][1]["failure_code"] == "gateway_registration_interrupted",
    )


def test_reconcile_unverified_is_residue() -> None:
    for label, gateway, resolve, connection in (
        ("the delete refused", None, None, None),
        ("the gateway list unreadable", Gateway(set(), list_readable=False), None, None),
        ("no management key", None, lambda ref: (_ for _ in ()).throw(RuntimeError("down")), None),
        ("no management binding", None, None, Connection(management_secret_ref=None)),
    ):
        row = Binding(uuid.uuid4())
        model = f"sovra-{row.id}"
        gateway = gateway or Gateway({model}, delete_works=label != "the delete refused")
        store = Store(row, connection or Connection())
        outcome = run(store, gateway, resolve)
        check(
            f"{label}: the model cannot be shown gone -> FAILED gateway_model_residue; the row was claimed interrupted first (F2, ADV-2) and the residue is a residue_remains audit",
            outcome
            == gr.RegistrationOutcome("FAILED", "gateway_model_residue", str(row.id), None, model)
            and store.finished
            == [
                (
                    row.id,
                    {
                        "observed": "registering",
                        "state": "failed",
                        "failure_code": "gateway_registration_interrupted",
                    },
                )
            ]
            and store.audits == [(row.id, gr.RESIDUE_REMAINS)]
            and store.residues(DEPLOYMENT) == [row.id],
        )


def test_reconcile_residue_retry() -> None:
    row = Binding(uuid.uuid4(), state="failed", failure_code="gateway_model_residue", age_s=0.0)
    model = f"sovra-{row.id}"
    row.gateway_model_id = model
    store, gateway = Store(row), Gateway({model}, delete_works=False)
    outcome = run(store, gateway)
    check(
        "a residue the gateway still holds and will not delete: FAILED residue, audited residue_remains, no state change",
        outcome
        == gr.RegistrationOutcome("FAILED", "gateway_model_residue", str(row.id), None, model)
        and store.finished == []
        and store.audits == [(row.id, "gateway_alias_binding.residue_remains")],
    )
    gateway.delete_works = True
    store.audits.clear()
    first = run(store, gateway)
    check(
        "a residue the gateway now deletes: CLEARED, audited residue_cleared once, no state change (failed is final), even inside the grace period",
        first
        == gr.RegistrationOutcome("CLEARED", "gateway_model_residue", str(row.id), None, model)
        and first.ok
        and store.finished == []
        and store.audits == [(row.id, "gateway_alias_binding.residue_cleared")]
        and model not in gateway.ids,
    )
    gateway.log.clear()
    second = run(store, gateway)
    check(
        "a second run on the cleared residue: the same answer, no gateway call at all (no longer pending, F2 ADV-3), no further audit",
        second == first
        and gateway.log == []
        and store.audits == [(row.id, "gateway_alias_binding.residue_cleared")],
    )
    row = Binding(
        uuid.uuid4(),
        state="failed",
        failure_code="gateway_model_residue",
        gateway_model_id="sovra-recorded",
    )
    store, gateway = Store(row), Gateway({"sovra-recorded"})
    run(store, gateway)
    check(
        "a residue is removed by the model id RECORDED on its row",
        gateway.log[0][1]["gateway_model_id"] == "sovra-recorded",
    )


def test_reconcile_removal_answer_is_exact() -> None:
    class Loose(Gateway):
        def remove(self, **kw: Any) -> gmr.GatewayAnswer:
            self.log.append(("remove", kw))
            return gmr.GatewayAnswer("UNREGISTERED")

    row = Binding(uuid.uuid4())
    store, gateway = Store(row), Loose({f"sovra-{row.id}"})
    outcome = run(store, gateway)
    check(
        "an interrupted registration whose removal answers UNREGISTERED (not exactly unregistered) is the residue, never reconciled",
        outcome.status == "FAILED" and outcome.code == "gateway_model_residue",
    )
    row = Binding(uuid.uuid4(), state="failed", failure_code="gateway_model_residue")
    store, gateway = Store(row), Loose({f"sovra-{row.id}"})
    outcome = run(store, gateway)
    check(
        "a residue whose removal answers UNREGISTERED is still FAILED residue, audited residue_remains",
        outcome.status == "FAILED"
        and store.audits == [(row.id, "gateway_alias_binding.residue_remains")],
    )


def test_unregister_retries_residue() -> None:
    row = Binding(uuid.uuid4(), state="failed", failure_code="gateway_model_residue", age_s=0.0)
    model = f"sovra-{row.id}"
    row.gateway_model_id = model

    class S(Store):
        def live(self, deployment_id: Any) -> list[Any]:
            return []

        def residues(self, deployment_id: Any) -> list[uuid.UUID]:
            self.asked.append(("residues", deployment_id))
            return [row.id]

    def unregister(store: Any, gateway: Gateway) -> list[gr.RegistrationOutcome]:
        return gr.unregister(
            store=store,
            resolve=lambda ref: KEY,
            gateway_unregister=lambda **_: gmr.GatewayAnswer("unregistered"),
            gateway_remove=gateway.remove,
            gateway_listed=gateway.listed,
            deployment_id=DEPLOYMENT,
        )

    store, gateway = S(row), Gateway({model})
    outcomes = unregister(store, gateway)
    check(
        "unregister (and stop) retry the deployment's residue bindings: the model removed, CLEARED, audited, the row unchanged",
        outcomes
        == [gr.RegistrationOutcome("CLEARED", "gateway_model_residue", str(row.id), None, model)]
        and store.asked[0] == ("residues", DEPLOYMENT)
        and model not in gateway.ids
        and store.audits == [(row.id, "gateway_alias_binding.residue_cleared")]
        and store.finished == [],
    )
    gateway.delete_works = False
    gateway.ids.add(model)
    store.audits.clear()
    outcomes = unregister(store, gateway)
    check(
        "a residue the gateway still will not delete stays visible in unregister's answer: FAILED residue (not ok)",
        [(o.status, o.code) for o in outcomes] == [("FAILED", "gateway_model_residue")]
        and not outcomes[0].ok,
    )


def test_reconcile_other_states() -> None:
    for state, code in (
        ("registered", None),
        ("unregistered", None),
        ("unregister_failed", "gateway_unregister_failed"),
        ("blocked", "management_binding_missing"),
        ("failed", "gateway_tool_call_unverified"),
        ("failed", "GATEWAY_MODEL_RESIDUE"),
        ("failed", "GATEWAY_REGISTRATION_INTERRUPTED"),
        # states are compared exactly
        ("FAILED", "gateway_model_residue"),
        (" failed", "gateway_model_residue"),
        ("FAILED", "gateway_registration_interrupted"),
        ("failed ", "gateway_registration_interrupted"),
        ("REGISTERING", None),
        (" registering", None),
    ):
        row = Binding(uuid.uuid4(), state=state, failure_code=code)
        store, gateway = Store(row), Gateway({f"sovra-{row.id}"})
        outcome = run(store, gateway)
        check(
            f"a binding {state} {code}: BLOCKED binding_not_pending, nothing touched",
            outcome == gr.RegistrationOutcome("BLOCKED", "binding_not_pending", str(row.id))
            and gateway.log == []
            and store.finished == []
            and store.audits == [],
        )
    store, gateway = Store(None), Gateway(set())
    check(
        "an unknown binding (or another deployment's): BLOCKED binding_not_found",
        run(store, gateway) == gr.RegistrationOutcome("BLOCKED", "binding_not_found")
        and store.asked[0][0] == DEPLOYMENT,
    )


def test_reconcile_answers_hold_no_key() -> None:
    row = Binding(uuid.uuid4())
    store, gateway = Store(row), Gateway({f"sovra-{row.id}"})
    text = repr(run(store, gateway).to_dict()) + repr(store.finished) + repr(store.audits)
    check("reconcile's answer and records hold no key", KEY not in text)


def test_reconcile_command() -> None:
    received: dict[str, Any] = {}
    saved = gr.reconcile

    class S:
        def deployment(self, project_id: Any, deployment_id: Any) -> Any:
            received["deployment"] = (project_id, deployment_id)

    def fake(**kw: Any) -> gr.RegistrationOutcome:
        received.update(kw)
        return gr.RegistrationOutcome("RECONCILED", "gateway_registration_interrupted", "b")

    gr.reconcile = fake
    project, deployment, binding = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    out = io.StringIO()
    try:
        args = cli._parser().parse_args(
            [
                "serving",
                "reconcile",
                "--organization-id",
                str(uuid.uuid4()),
                "--project-id",
                str(project),
                "--deployment-id",
                str(deployment),
                "--binding-id",
                str(binding),
            ]
        )
        with contextlib.redirect_stdout(out):
            code = cli._gateway_command(
                args,
                {"SOVRA_OPENBAO_ADDR": "https://bao.example", "SOVRA_OPENBAO_TOKEN": "t"},
                uuid.uuid4(),
                project,
                {"store": S(), "gateway_remove": "the-remove", "gateway_listed": "the-listed"},
            )
    finally:
        gr.reconcile = saved
    check(
        "serving reconcile: checks the deployment in this project, then reconciles that binding with the removal and the list read",
        received.get("deployment") == (project, deployment)
        and received.get("binding_id") == binding
        and received.get("deployment_id") == deployment
        and received.get("gateway_remove") == "the-remove"
        and received.get("gateway_listed") == "the-listed"
        and code == cli.EXIT_OK
        and json.loads(out.getvalue())
        == {"status": "RECONCILED", "code": "gateway_registration_interrupted", "binding_id": "b"},
    )
    for status, exit_code in (
        ("BLOCKED", cli.EXIT_BLOCKED),
        ("FAILED", cli.EXIT_BLOCKED),
        ("CLEARED", cli.EXIT_OK),
    ):
        gr.reconcile = lambda _status=status, **kw: gr.RegistrationOutcome(_status, "x")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli._gateway_command(args, {}, uuid.uuid4(), project, {"store": S()})
        finally:
            gr.reconcile = saved
        check(f"serving reconcile answered {status}: exit {exit_code}", code == exit_code)


def test_listed_port() -> None:
    seen: list[Any] = []
    saved = gmr.model_listed
    gmr.model_listed = lambda **kw: seen.append(kw) or True
    try:
        given = object()
        *_, listed = cli._gateway_ports(
            {"SOVRA_OPENBAO_ADDR": "https://bao.example", "SOVRA_OPENBAO_TOKEN": "t"},
            uuid.uuid4(),
            "the-store",
            given,
        )
        answer = listed(base_url="https://gw.example", management_key=KEY, gateway_model_id="m")
    finally:
        gmr.model_listed = saved
    check(
        "the command's list read is model_listed under the connection's policy",
        answer is True
        and seen
        == [
            {
                "policy": given,
                "base_url": "https://gw.example",
                "management_key": KEY,
                "gateway_model_id": "m",
            }
        ],
    )


def test_model_listed() -> None:
    import test_ftf_1006_p3a as p3a

    for label, answers, expected in (
        (
            "listed",
            ((200, {"data": [{"model_name": "a", "model_info": {"id": "sovra-x"}}]}),),
            True,
        ),
        (
            "absent",
            ((200, {"data": [{"model_name": "a", "model_info": {"id": "sovra-y"}}]}),),
            False,
        ),
        ("empty", ((200, {"data": []}),), False),
        ("a 500", ((500, {"data": []}),), None),
        ("not JSON", ((200, b"<html>"),), None),
        ("an entry without model_info", ((200, {"data": [{"model_name": "a"}]}),), None),
        ("unreachable", (gmr.OutboundGuardError("down"),), None),
        ("dropped", (gmr.HTTPException("x"),), None),
        ("denied", (gmr.OutboundPolicyError("no"),), None),
    ):
        gateway = p3a.Gateway(*answers)
        gateway.pre_list = None
        with p3a.scripted(gateway):
            got = gmr.model_listed(
                base_url="https://gw.example/",
                management_key=KEY,
                policy=p3a.POLICY,
                gateway_model_id="sovra-x",
            )
        check(
            f"model_listed, {label}: {expected}, one GET of the list with the management key",
            got is expected
            and [(c["method"], c["url"]) for c in gateway.calls]
            == [("GET", "https://gw.example/model/info")]
            and gateway.calls[0]["headers"]["Authorization"] == f"Bearer {KEY}",
        )


# -- A2: serving start ending its own deployment unregisters it ----------------------------------


def test_start_ending_unregisters() -> None:
    def row_in(state: str) -> vc.DeploymentRow:
        return vc.DeploymentRow(
            id=deployment, project_id=str(uuid.uuid4()), model_version_id=str(uuid.uuid4()),
            deployment_key="k", serving_provider="local_nvidia", serving_config_sha256="0" * 64,
            weights_digest="sha256:" + "0" * 64, vllm_version="0.34.0", endpoint="127.0.0.1:1",
            health_endpoint="127.0.0.1:2", provider_ref="lease", state=state,
            failure_code="engine_exited" if state == "terminated" else None,
        )  # fmt: skip

    deployment = str(uuid.uuid4())
    calls: list[Any] = []
    saved = (cli._unregister_after_stop, cli.ServingController.start)
    cli._unregister_after_stop = lambda env, org, deployment, options: calls.append(deployment) or [
        {"status": "UNREGISTERED"}
    ]
    out = io.StringIO()
    try:
        for state, expect in (("terminated", True), ("ready", False)):
            row = row_in(state)
            calls.clear()
            cli.ServingController.start = lambda self, _row=row, **kw: vc.ServingOutcome(
                "FAILED", "engine_exited", _row
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(
                    ["serving", "start", "--organization-id", str(uuid.uuid4()), "--project-id", str(uuid.uuid4()),
                     "--model-version-id", str(uuid.uuid4()), "--deployment-key", "k", "--config", str(_config())],
                    env=_env(),
                    host=t2.t5.Host(),
                    store="s",
                    secrets_source="x",
                    lease_store=t2.t803.FakeLeaseStore(),
                    termination_facts=t2.t803.FakeFacts(),
                    object_store=t2.t5.Store(),
                )  # fmt: skip
            answer = json.loads(out.getvalue().strip().splitlines()[-1])
            check(
                f"start ({state}): the command ran start (not a usage error)",
                answer.get("status") == "FAILED",
            )
            if expect:
                check(
                    "a start that ends its own deployment (terminated) unregisters that deployment, and says so",
                    calls == [uuid.UUID(deployment)]
                    and answer.get("gateway") == [{"status": "UNREGISTERED"}],
                )
            else:
                check(
                    "a start whose deployment is not terminated unregisters nothing",
                    calls == [] and "gateway" not in answer,
                )
    finally:
        cli._unregister_after_stop, cli.ServingController.start = saved


def _config() -> Path:
    path = Path(tempfile.mkdtemp()) / "serving.json"
    path.write_text(json.dumps(t2.SERVING))
    return path


def _env() -> dict[str, str]:
    run_dir = tempfile.mkdtemp()
    return {
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": "18001",
        "SOVRA_SERVING_HEALTH_PORT": "18002",
        "SOVRA_SERVING_ENGINE_PORT": "18003",
        "SOVRA_SERVING_API_KEY_REF": t2.p1.SECRET_REF,
        "SOVRA_SERVING_APPROVED_ROOTS": run_dir,
        "SOVRA_SERVING_RUN_DIR": run_dir,
        "SOVRA_SERVING_MIN_VRAM_GB": "8",
    }


# -- A2: F32, the management binding's reference format ------------------------------------------


def test_management_ref_validated() -> None:
    from app.litellm.connection_crud import apply_edits
    from app.litellm.connection_schema import LiteLLMConnection, LiteLLMConnectionValidationError

    def edit(value: Any) -> str:
        connection = LiteLLMConnection(
            organization_id=uuid.uuid4(),
            name="gw",
            base_url="https://gw.example",
            secret_ref="openbao://kv/litellm/inference/key",
            status="active",
        )
        try:
            apply_edits(
                connection, name=None, base_url=None, secret_ref=None, management_secret_ref=value
            )
        except LiteLLMConnectionValidationError:
            return "refused"
        return connection.management_secret_ref

    check(
        "a management reference in the openbao:// form is accepted as given",
        edit("openbao://kv/litellm/mgmt/key") == "openbao://kv/litellm/mgmt/key",
    )
    for label, value in (
        ("a raw key", "sk-" + "a" * 40),
        ("a bearer token", "Bearer abc.def.ghi"),
        ("no scheme", "kv/litellm/mgmt/key"),
        ("the empty string", ""),
        ("too long", "openbao://kv/" + "a" * 600),
        ("not a string", 7),
    ):
        check(f"a management reference that is {label} is refused (F32)", edit(value) == "refused")


# -- the SQL store and the store functions ---------------------------------------------------------


def test_sql_store_binding_and_audit() -> None:
    from workers.deploy import gateway_registration_binding as gb

    opened: list[Any] = []

    @contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        opened.append((factory, context.organization_id))
        yield "session"

    class Row:
        id, connection_id, gateway_model_id = uuid.UUID(int=7), uuid.UUID(int=8), "sovra-7"
        state, failure_code = "registering", None

    seen: list[Any] = []
    saved = (gb.tenant_scoped_session_for, gb.binding_of, gb.audit_binding)
    gb.tenant_scoped_session_for = session_for
    gb.binding_of = lambda s, c, d, b: seen.append(("of", s, c.organization_id, d, b)) or (
        (Row(), 1234.5) if b == uuid.UUID(int=7) else None
    )
    gb.audit_binding = lambda s, c, a, **kw: seen.append(("audit", s, a.actor_id, kw))
    org = uuid.uuid4()
    try:
        store = gb.SqlRegistrationStore("factory", org, request_id="r")
        value = store.binding(DEPLOYMENT, uuid.UUID(int=7))
        missing = store.binding(DEPLOYMENT, uuid.UUID(int=9))
        store.audit(uuid.UUID(int=7), "gateway_alias_binding.residue_cleared")
    finally:
        gb.tenant_scoped_session_for, gb.binding_of, gb.audit_binding = saved
    check(
        "the SQL store reads one binding of the deployment as a plain value with its database-clock age",
        value
        == gb.BindingValue(
            uuid.UUID(int=7), uuid.UUID(int=8), "sovra-7", "registering", None, 1234.5
        )
        and missing is None
        and seen[0] == ("of", "session", org, DEPLOYMENT, uuid.UUID(int=7)),
    )
    check(
        "the SQL store audits as the gateway-registration actor in this organization's session",
        seen[-1]
        == (
            "audit",
            "session",
            "gateway-registration",
            {"binding_id": uuid.UUID(int=7), "action": "gateway_alias_binding.residue_cleared"},
        )
        and opened == [("factory", org)] * 3,
    )


def test_sql_store_residues() -> None:
    from workers.deploy import gateway_registration_binding as gb

    @contextlib.contextmanager
    def session_for(factory: Any, context: Any) -> Any:
        yield "session"

    seen: list[Any] = []
    saved = (gb.tenant_scoped_session_for, gb.residue_bindings)
    gb.tenant_scoped_session_for = session_for
    gb.residue_bindings = lambda s, c, d: seen.append((s, c.organization_id, d)) or [
        uuid.UUID(int=3)
    ]
    org = uuid.uuid4()
    try:
        got = gb.SqlRegistrationStore("factory", org, request_id="r").residues(DEPLOYMENT)
    finally:
        gb.tenant_scoped_session_for, gb.residue_bindings = saved
    check(
        "the SQL store lists the deployment's residue bindings in this organization's session",
        got == [uuid.UUID(int=3)] and seen == [("session", org, DEPLOYMENT)],
    )


def test_store_functions() -> None:
    from app.db.tenant_context import TenantContext
    from app.serving import gateway_alias_binding_store as bs
    from app.serving.serving_deployment_store import ServingDeploymentActor

    org = uuid.uuid4()
    context = TenantContext(organization_id=org)
    actor = ServingDeploymentActor(
        actor_type="worker", actor_id="gateway-registration", request_id="r"
    )
    written: list[Any] = []
    saved = bs.write_audit_event
    # the written event (FTF-1006-P3a-F3 stamps its created_at after the row lock)
    bs.write_audit_event = lambda session, **kw: written.append(kw) or SimpleNamespace()
    try:
        bs.audit_binding(
            "s",
            context,
            actor,
            binding_id=uuid.UUID(int=7),
            action="gateway_alias_binding.residue_remains",
        )
        refused = []
        for action in (
            "gateway_alias_binding.registered",
            "gateway_alias_binding.residue_cleared ",
            "x",
        ):
            try:
                bs.audit_binding("s", context, actor, binding_id=uuid.UUID(int=7), action=action)
            except bs.GatewayAliasBindingError as exc:
                refused.append(exc.code)
    finally:
        bs.write_audit_event = saved
    check(
        "audit_binding writes one content-free row about the binding, and only the reconcile actions",
        written
        == [
            {
                "organization_id": org,
                "actor_type": "worker",
                "actor_id": "gateway-registration",
                "action": "gateway_alias_binding.residue_remains",
                "resource_type": "gateway_alias_binding",
                "resource_id": str(uuid.UUID(int=7)),
                "request_id": "r",
            }
        ]
        and refused == ["invalid_request"] * 3
        and bs.AUDIT_ONLY
        == {"gateway_alias_binding.residue_cleared", "gateway_alias_binding.residue_remains"},
    )
    captured: list[Any] = []

    class Result:
        def __init__(self, row: Any) -> None:
            self.row = row

        def first(self) -> Any:
            return self.row

    saved_exec = bs.execute_tenant_scoped
    bs.execute_tenant_scoped = lambda session, organization_id, statement: captured.append(
        (organization_id, statement)
    ) or Result(("ROW", 61.25))
    try:
        found = bs.binding_of("s", context, DEPLOYMENT, uuid.UUID(int=7))
        bs.execute_tenant_scoped = lambda session, organization_id, statement: Result(None)
        none = bs.binding_of("s", context, DEPLOYMENT, uuid.UUID(int=7))
    finally:
        bs.execute_tenant_scoped = saved_exec
    from sqlalchemy.dialects import postgresql

    class Rows(list):
        def scalar(self) -> Any:
            return None

    residue_sql: list[Any] = []

    def fake_exec(session: Any, organization_id: Any, statement: Any) -> Any:
        residue_sql.append((organization_id, statement))
        if len(residue_sql) == 1:
            return Rows([(uuid.UUID(int=4), "gateway_model_residue")])
        return Rows()  # no residue audit yet: pending

    bs.execute_tenant_scoped = fake_exec
    try:
        residues = bs.residue_bindings("s", context, DEPLOYMENT)
    finally:
        bs.execute_tenant_scoped = saved_exec
    rendered = str(
        residue_sql[0][1].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    check(
        "residue_bindings selects this organization's, this deployment's failed gateway_model_residue binding ids",
        residues == [uuid.UUID(int=4)]
        and residue_sql[0][0] == org
        and f"organization_id = '{org}'" in rendered
        and f"deployment_id = '{DEPLOYMENT}'" in rendered
        and "state = 'failed'" in rendered
        and "'gateway_model_residue'" in rendered
        and "'gateway_registration_interrupted'" in rendered
        and len(residue_sql) == 2
        and residue_sql[1][0] == org,
    )
    sql = str(
        captured[0][1].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    check(
        "binding_of filters this organization, this deployment and this id, ages by now() - created_at, returns (row, seconds) or None",
        found == ("ROW", 61.25)
        and none is None
        and captured[0][0] == org
        and f"organization_id = '{org}'" in sql
        and f"deployment_id = '{DEPLOYMENT}'" in sql
        and f"id = '{uuid.UUID(int=7)}'" in sql
        and "now() - gateway_alias_bindings.created_at" in sql
        and "EXTRACT(epoch" in sql,
    )


def main() -> None:
    # FTF-TESTXMOD-F1: key_deletion() drives t2.run_mode, whose checks record into
    # test_ftf_1003_p2's collector; the guard fails this run on any of them.
    guard = collectors_guard.start(__file__)
    key_deletion()
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    failures = FAILURES + guard.foreign_failures()
    if failures:
        print(f"{CID}: {len(failures)} failed")
        for failure in failures:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
