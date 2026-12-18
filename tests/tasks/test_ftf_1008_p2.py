# ruff: noqa: E501
"""FTF-1008-P2 -- `serving stage` / `serving unstage`, without a database or a gateway (the live
path, on the real LiteLLM proxy, OpenBao and PostgreSQL, is section 9 of
tests/integration/test_ftf_1006_p3b_tool_call_litellm.py).

  A  `stage_candidate`, in order: a deployment not ready, a serving gate refusal (licence, role),
     a missing / foreign / unregistered binding and an alias outside `sovra-staging/` are each
     REFUSED before anything is written; then `created` -> `staging`; a missing or failing
     secret, an engine that does not answer, a gateway that cannot be reached or answers 5xx
     (`blocked`, Law 17), a refused call, an answer from another entry / backend / model, and a
     failed tool round trip each end the staging with their code and never qualify; a passed
     smoke commits through `store.qualify` with the evidence of exactly what was smoked, and a
     refusal there is FAILED. Keys never reach the answer.
  B  `gateway_chat`: one uncached chat call to the gateway model id (never the alias), then the
     gateway's record of that id; the answering entry, backend and fallbacks read from the
     gateway's own headers; `answered_by_deployment` requires every clause.
  C  `evidence_sha256` binds every field.
  D  `qualify_staging`: the staging FOR UPDATE, the deployment FOR SHARE, the binding re-read
     without a row lock (FTF-1006-P3a-F2 keeps that table's only lock on registration); any drift
     or a gate refusal is `failed` with its reason (the gate never runs on drift); a passed gate
     is `qualified` with the evidence; an unknown id is not_found, a staging no longer `staging`
     state_changed.
  E  the SQL binding: `serving_gate` falls back to the adapter gate only on `not_weight_backed`;
     `lock_gate_rows` locks the version's artifact and active role rows FOR SHARE, in this
     organization; `qualify` locks them before the gate, in the same session; `withdraw` refuses
     a staging of another project; the smoke transport answers status 0 when a call cannot be
     made.
  F  the CLI: `serving stage` / `serving unstage` parse, dispatch, print one JSON answer, exit 0
     only on QUALIFIED / WITHDRAWN, and map store refusals to BLOCKED with the code.

Run: python3 tests/tasks/test_ftf_1008_p2.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api")]

from packages.security.outbound_guard import OutboundGuardError, OutboundPolicyError  # noqa: E402
from workers.deploy import staging_deployment as sd  # noqa: E402
from workers.deploy import staging_deployment_binding as sdb_module  # noqa: E402
from workers.deploy import staging_gate as gate_module  # noqa: E402

from app.db.tenant_context import TenantContext  # noqa: E402
from app.serving import deployment_staging_store as staging_store  # noqa: E402
from app.serving.serving_deployment_store import (  # noqa: E402
    ServingDeploymentActor,
    ServingDeploymentError,
)

CRITERION = "FTF-1008-P2"
FAILURES: list[str] = []
ds: Any = staging_store
sdb: Any = sdb_module
gm: Any = gate_module
ORG = uuid.uuid4()
CTX = TenantContext(organization_id=ORG)
ACTOR = ServingDeploymentActor(actor_type="worker", actor_id="staging", request_id="r-1008")
SMOKE = "cd" * 32
SERVED = "Acme/Base-7B"
ENDPOINT = "Node-7.Serving:8000"
API_BASE = f"http://{ENDPOINT}/v1"
MODEL_ID = "Sovra-Binding-1"
ALIAS = "sovra-staging/acme-1"
MGMT_KEY = "sk-mgmt-" + "m" * 24
ENGINE_KEY = "sk-engine-" + "e" * 24

_spec = importlib.util.spec_from_file_location(
    "ftf1008p1_for_p2", ROOT / "tests/tasks/test_ftf_1008_p1.py"
)
assert _spec is not None and _spec.loader is not None
p1: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(p1)
Result, Session, render = p1.Result, p1.Session, p1.render
from app.serving import deployment_staging_locks as locks_module  # noqa: E402

locks: Any = locks_module


@contextlib.contextmanager
def doubles(results: list[Any]) -> Iterator[tuple[list[tuple[Any, Any]], list[dict[str, Any]]]]:
    """P1's statement doubles, also standing in for the lock module's statement runner (the
    store's locked reads run there), so every statement lands in one ordered record."""
    with p1.doubles(results) as recorded:
        saved = locks.execute_tenant_scoped
        locks.execute_tenant_scoped = lambda *args: ds.execute_tenant_scoped(*args)
        try:
            yield recorded
        finally:
            locks.execute_tenant_scoped = saved


def check(description: str, condition: object) -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(description)


# --- A ---------------------------------------------------------------------------------------------


class FakeStore:
    """The staging store, recording every call; each answer is configurable."""

    def __init__(self, **over: Any) -> None:
        self.project = uuid.uuid4()
        self.deployment_id = uuid.uuid4()
        self.binding_id = uuid.uuid4()
        self.version = uuid.uuid4()
        self.staging = uuid.uuid4()
        self.calls: list[tuple[str, Any]] = []
        self.deployment_row = SimpleNamespace(
            state="ready", model_version_id=self.version, endpoint=ENDPOINT,
            engine_key_ref="openbao://engine", serving_config_sha256="1" * 64,
        )  # fmt: skip
        self.binding_row: Any = SimpleNamespace(
            deployment_id=self.deployment_id, connection_id=uuid.uuid4(), alias=ALIAS,
            gateway_model_id=MODEL_ID, state="registered",
        )  # fmt: skip
        self.connection_row = SimpleNamespace(
            base_url="https://gw.example", management_secret_ref="openbao://mgmt"
        )
        self.gate_error: str | None = None
        self.tools = "verified"
        self.qualify_answer: str | None = None
        self.withdraw_answer = False
        for name, value in over.items():
            setattr(self, name, value)

    def deployment(self, project_id: Any, deployment_id: Any) -> Any:
        self.calls.append(("deployment", (project_id, deployment_id)))
        return self.deployment_row

    def binding(self, deployment_id: Any, binding_id: Any) -> Any:
        self.calls.append(("binding", (deployment_id, binding_id)))
        return self.binding_row

    def connection(self, connection_id: Any) -> Any:
        self.calls.append(("connection", connection_id))
        return self.connection_row

    def gate(self, project_id: Any, model_version_id: Any) -> None:
        self.calls.append(("gate", (project_id, model_version_id)))
        if self.gate_error is not None:
            raise ServingDeploymentError(self.gate_error)

    def tool_calls(self, project_id: Any, deployment_id: Any) -> str:
        self.calls.append(("tool_calls", (project_id, deployment_id)))
        return self.tools

    def create(self, deployment_id: Any, binding_id: Any) -> Any:
        self.calls.append(("create", (deployment_id, binding_id)))
        return self.staging

    def transition(self, staging_id: Any, **fields: Any) -> None:
        self.calls.append(("transition", (staging_id, fields)))

    def qualify(self, staging_id: Any, **fields: Any) -> str | None:
        self.calls.append(("qualify", (staging_id, fields)))
        return self.qualify_answer

    def withdraw(self, project_id: Any, staging_id: Any, *, interrupt_after: Any) -> bool:
        self.calls.append(("withdraw", (project_id, staging_id, interrupt_after)))
        return self.withdraw_answer

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def writes(self) -> list[str]:
        return [n for n in self.names() if n in ("create", "transition", "qualify", "withdraw")]

    def ended(self) -> Any:
        last = [args for name, args in self.calls if name == "transition"]
        return last[-1][1] if last else None


def good_answer(**over: Any) -> sd.SmokeAnswer:
    fields: dict[str, Any] = {
        "status": 200, "answered_id": MODEL_ID, "answered_api_base": API_BASE, "fallbacks": "0",
        "routed_model": f"openai/{SERVED}", "routed_api_base": API_BASE, "completed": True,
    }  # fmt: skip
    fields.update(over)
    return sd.SmokeAnswer(**fields)


def good_route(**over: Any) -> sd.SmokeAnswer:
    fields: dict[str, Any] = {
        "status": 200, "routed_model": f"openai/{SERVED}", "routed_api_base": API_BASE,
    }  # fmt: skip
    fields.update(over)
    return sd.SmokeAnswer(**fields)


def run_stage(store: FakeStore, **over: Any) -> tuple[sd.StagingOutcome, dict[str, list[Any]]]:
    seen: dict[str, list[Any]] = {"resolve": [], "engine": [], "route": [], "chat": [], "probe": []}

    def resolve(ref: str) -> str:
        seen["resolve"].append(ref)
        if over.get("resolve_error"):
            raise RuntimeError("bao down")
        return MGMT_KEY if ref == "openbao://mgmt" else ENGINE_KEY

    def drip(step: str) -> None:
        if step in over.get("drip", ()):
            now[0] += over.get("drip_s", 0.0)

    now = over.get("now", [0.0])

    def engine_models(endpoint: str, key: str) -> str | None:
        seen["engine"].append((endpoint, key))
        drip("engine")
        return over.get("served", SERVED)

    def chat(base_url: str, model: str, key: str, nonce: str) -> Any:
        seen["chat"].append((base_url, model, key, nonce))
        drip("chat")
        if over.get("chat_error"):
            raise OSError("reset")
        return over.get("answer", good_answer())

    def route(base_url: str, model: str, key: str) -> Any:
        seen["route"].append((base_url, model, key))
        drip("route")
        if over.get("route_error"):
            raise OSError("reset")
        return over.get("route", good_route())

    def probe(base_url: str, model: str, key: str) -> Any:
        seen["probe"].append((base_url, model, key))
        drip("probe")
        if over.get("probe_error"):
            raise RuntimeError("probe")
        return over.get("report", SimpleNamespace(ok=True, code="verified"))

    outcome = sd.stage_candidate(
        store=store, resolve=resolve, engine_models=engine_models, gateway_chat=chat,
        gateway_route=route, gateway_probe=probe, clock=over.get("clock", lambda: 0.0), project_id=store.project, deployment_id=store.deployment_id,
        binding_id=store.binding_id, nonce="n-1",
    )  # fmt: skip
    return outcome, seen


def part_a_stage() -> None:
    # refusals before anything is written
    refusals: list[tuple[str, dict[str, Any], str]] = [
        (
            "a deployment not ready (fault: non-ready deployment accepted)",
            {"deployment_row": SimpleNamespace(state="starting", model_version_id=uuid.uuid4())},
            "deployment_not_ready",
        ),
        (
            "a deployment state that only resembles ready",
            {"deployment_row": SimpleNamespace(state="READY", model_version_id=uuid.uuid4())},
            "deployment_not_ready",
        ),
        (
            "a licence not accepted (fault: licence check skipped)",
            {"gate_error": "license_not_accepted"},
            "license_not_accepted",
        ),
        (
            "a role revoked (fault: revoked role accepted)",
            {"gate_error": "model_version_not_approved"},
            "model_version_not_approved",
        ),
        (
            "an adapter refused by its own gate",
            {"gate_error": "adapter_not_approved"},
            "adapter_not_approved",
        ),
        ("no such binding", {"binding_row": None}, "binding_not_found"),
    ]
    for label, over, code in refusals:
        store = FakeStore(**over)
        outcome, seen = run_stage(store)
        check(
            f"A: {label} -> REFUSED {code}, nothing written, no secret resolved, no gateway call",
            (outcome.status, outcome.code) == ("REFUSED", code)
            and store.writes() == []
            and not seen["resolve"]
            and not seen["chat"]
            and not outcome.ok,
        )
    for label, binding_over, code in (
        (
            "a binding of another deployment",
            {"deployment_id": uuid.uuid4()},
            "binding_not_of_deployment",
        ),
        ("a binding not registered", {"state": "unregistered"}, "binding_not_registered"),
        (
            "a binding state that only resembles registered",
            {"state": "Registered"},
            "binding_not_registered",
        ),
        (
            "a registered binding without a gateway model id",
            {"gateway_model_id": None},
            "binding_not_registered",
        ),
        (
            "an alias outside the staging namespace (fault: non-staging alias accepted)",
            {"alias": "acme/prod-1"},
            "alias_not_staging_namespace",
        ),
        (
            "an alias that only contains the namespace",
            {"alias": "acme/sovra-staging/x"},
            "alias_not_staging_namespace",
        ),
        (
            "a degenerate staging alias 'sovra-staging/'",
            {"alias": "sovra-staging/"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging//x'",
            {"alias": "sovra-staging//x"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/x/'",
            {"alias": "sovra-staging/x/"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/.x'",
            {"alias": "sovra-staging/.x"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/-x'",
            {"alias": "sovra-staging/-x"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/x//y'",
            {"alias": "sovra-staging/x//y"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/X'",
            {"alias": "sovra-staging/X"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/x y'",
            {"alias": "sovra-staging/x y"},
            "staging_alias_invalid",
        ),
        (
            "a degenerate staging alias 'sovra-staging/x\n'",
            {"alias": "sovra-staging/x\n"},
            "staging_alias_invalid",
        ),
        (
            "an alias with the namespace's name but not its separator",
            {"alias": "sovra-stagingx/1"},
            "alias_not_staging_namespace",
        ),
    ):
        store = FakeStore()
        store.binding_row = SimpleNamespace(**{**vars(store.binding_row), **binding_over})
        outcome, seen = run_stage(store)
        check(
            f"A: {label} -> REFUSED {code}, nothing written, no gateway call",
            (outcome.status, outcome.code) == ("REFUSED", code)
            and store.writes() == []
            and not seen["chat"]
            and outcome.alias
            == (
                store.binding_row.alias
                if code in ("alias_not_staging_namespace", "staging_alias_invalid")
                else None
            ),
        )
    store = FakeStore()
    run_stage(store)
    check(
        "A: the gate runs for the deployment's recorded version in the asked project, before the binding is read",
        store.names()[:3] == ["deployment", "gate", "binding"]
        and store.calls[1][1] == (store.project, store.version)
        and store.calls[0][1] == (store.project, store.deployment_id)
        and store.calls[2][1] == (store.deployment_id, store.binding_id),
    )
    check(
        "A: tool calls are read for the deployment itself (its compiled parser, FTF-1006-P2b-A1), "
        "never by its model version",
        [args for name, args in store.calls if name == "tool_calls"]
        == [(store.project, store.deployment_id)]
        and store.deployment_id != store.version,
    )

    for alias in ("sovra-staging/a", "sovra-staging/0", "sovra-staging/acme-1/b.c-d_e", ALIAS):
        store = FakeStore()
        store.binding_row = SimpleNamespace(**{**vars(store.binding_row), "alias": alias})
        outcome, _ = run_stage(store)
        check(
            f"A: a staging alias that names something ({alias!r}) qualifies",
            outcome.status == "QUALIFIED",
        )

    # the happy path
    store = FakeStore()
    outcome, seen = run_stage(store)
    qualify = [args for name, args in store.calls if name == "qualify"]
    expected = sd.evidence_sha256(
        deployment_id=str(store.deployment_id), serving_config_sha256="1" * 64,
        gateway_model_id=MODEL_ID, alias=ALIAS, nonce="n-1",
        answered_by=f"openai/{SERVED}@{API_BASE}", tool_calls="verified",
    )  # fmt: skip
    check(
        f"A: a passed smoke is QUALIFIED with tool_calls verified ({outcome.to_dict()})",
        outcome.ok
        and outcome.to_dict()
        == {"status": "QUALIFIED", "staging_id": str(store.staging), "alias": ALIAS,
            "gateway_model_id": MODEL_ID, "tool_calls": "verified"},
    )  # fmt: skip
    check(
        "A: the staging is created for this deployment and binding, moved created -> staging, then committed through qualify",
        [n for n in store.writes()] == ["create", "transition", "qualify"]
        and store.calls[store.names().index("create")][1] == (store.deployment_id, store.binding_id)
        and store.ended() == {"observed": "created", "state": "staging"},
    )
    check(
        "A: qualify carries the evidence of exactly what was smoked and re-gates the deployment's version in this project",
        len(qualify) == 1
        and qualify[0][0] == store.staging
        and qualify[0][1]
        == {
            "smoke_evidence_sha256": expected,
            "project_id": store.project,
            "model_version_id": store.version,
        },
    )
    check(
        "A: the smoke goes to the binding's gateway model id (never the alias) with the management key; the engine is read on its endpoint with the engine key",
        seen["chat"] == [("https://gw.example", MODEL_ID, MGMT_KEY, "n-1")]
        and seen["engine"] == [(ENDPOINT, ENGINE_KEY)]
        and seen["probe"] == [("https://gw.example", MODEL_ID, MGMT_KEY)],
    )
    check(
        "A: no key in the answer",
        MGMT_KEY not in json.dumps(outcome.to_dict())
        and ENGINE_KEY not in json.dumps(outcome.to_dict()),
    )
    store = FakeStore(tools="not_served")
    outcome, seen = run_stage(store)
    check(
        "A: a version that serves no tool calls qualifies without the tool round trip (not_served)",
        outcome.status == "QUALIFIED"
        and outcome.tool_calls == "not_served"
        and seen["probe"] == [],
    )
    for value in (" not_served", "NOT_SERVED", "not_served "):
        store = FakeStore(tools=value)
        outcome, seen = run_stage(store)
        check(
            f"A: a tool verdict that only resembles not_served ({value!r}) still runs the tool round trip",
            outcome.tool_calls == "verified" and len(seen["probe"]) == 1,
        )
    store = FakeStore(qualify_answer="license_not_accepted")
    outcome, _ = run_stage(store)
    check(
        "A: a refusal at commit (fault: licence revoked between smoke and commit accepted) is FAILED with its code",
        (outcome.status, outcome.code, outcome.ok) == ("FAILED", "license_not_accepted", False)
        and outcome.staging_id == str(store.staging),
    )

    # the smoke's failures: never qualified
    ends: list[tuple[str, dict[str, Any], dict[str, Any], str, str]] = [
        (
            "a gateway that cannot be reached",
            {},
            {"answer": sd.SmokeAnswer(0)},
            "blocked",
            "gateway_unavailable",
        ),
        ("a smoke call that raises", {}, {"chat_error": True}, "blocked", "gateway_unavailable"),
        (
            "a gateway 500 (fault: gateway 5xx qualifies)",
            {},
            {"answer": sd.SmokeAnswer(500)},
            "blocked",
            "gateway_unavailable",
        ),
        ("a gateway 503", {}, {"answer": sd.SmokeAnswer(503)}, "blocked", "gateway_unavailable"),
        ("a gateway 599", {}, {"answer": sd.SmokeAnswer(599)}, "blocked", "gateway_unavailable"),
        (
            "a refused call (fault: failed smoke qualifies)",
            {},
            {"answer": sd.SmokeAnswer(404)},
            "failed",
            "smoke_refused",
        ),
        ("a 499", {}, {"answer": sd.SmokeAnswer(499)}, "failed", "smoke_refused"),
        (
            "a 200 without a completion (pre-review r1: failed smoke qualifies)",
            {},
            {"answer": good_answer(completed=False)},
            "failed",
            "smoke_no_completion",
        ),
        (
            "a completion flag that is truthy but not True",
            {},
            {"answer": good_answer(completed=1)},
            "failed",
            "smoke_no_completion",
        ),
        ("a 201", {}, {"answer": sd.SmokeAnswer(201)}, "failed", "smoke_refused"),
        (
            "an answer from another gateway entry (fault: smoke from another gateway model accepted)",
            {},
            {"answer": good_answer(answered_id="foreign-1")},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "an answer from another backend",
            {},
            {"answer": good_answer(answered_api_base="http://10.9.9.9:8000/v1")},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "an answer after a fallback",
            {},
            {"answer": good_answer(fallbacks="1")},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "an answer without the fallback header",
            {},
            {"answer": good_answer(fallbacks=None)},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "a gateway entry routed to another model",
            {},
            {"answer": good_answer(routed_model="openai/other")},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "a gateway entry routed without the provider prefix",
            {},
            {"answer": good_answer(routed_model=SERVED)},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "a gateway entry routed to another backend",
            {},
            {"answer": good_answer(routed_api_base="http://10.9.9.9:8000/v1")},
            "failed",
            "smoke_wrong_model",
        ),
        (
            "a failed tool round trip",
            {},
            {"report": SimpleNamespace(ok=False, code="tool_call_in_text")},
            "failed",
            "smoke_tool_call_unverified",
        ),
        (
            "a tool report that is truthy but not True",
            {},
            {"report": SimpleNamespace(ok=1, code="verified")},
            "failed",
            "smoke_tool_call_unverified",
        ),
        (
            "a tool round trip the gateway did not answer (FTF-1008-P2-F2: outage is blocked)",
            {},
            {"report": sd.ProbeOutcome(False, "tool_call_request_failed", True)},
            "blocked",
            "gateway_unavailable",
        ),
        (
            "an unavailable flag that is truthy but not True",
            {},
            {"report": SimpleNamespace(ok=False, code="tool_call_request_failed", unavailable=1)},
            "failed",
            "smoke_tool_call_unverified",
        ),
        (
            "a tool round trip the gateway answered wrongly",
            {},
            {"report": sd.ProbeOutcome(False, "tool_call_in_text", False)},
            "failed",
            "smoke_tool_call_unverified",
        ),
        (
            "a tool round trip that raises",
            {},
            {"probe_error": True},
            "failed",
            "smoke_tool_call_unverified",
        ),
    ]
    # before anything is written: secrets, the engine and the gateway's route of the binding
    early: list[tuple[str, dict[str, Any], dict[str, Any], str, str]] = [
        (
            "a connection without a management secret",
            {"connection_row": SimpleNamespace(base_url="https://gw", management_secret_ref=None)},
            {},
            "BLOCKED",
            "secret_unavailable",
        ),
        (
            "a deployment without an engine key",
            {},
            {"_engine_key_ref": None},
            "BLOCKED",
            "secret_unavailable",
        ),
        (
            "the secret backend failing",
            {},
            {"resolve_error": True},
            "BLOCKED",
            "secret_unavailable",
        ),
        ("an engine that does not answer", {}, {"served": None}, "BLOCKED", "engine_unreachable"),
        (
            "a route read that cannot be made",
            {},
            {"route": sd.SmokeAnswer(0)},
            "BLOCKED",
            "gateway_unavailable",
        ),
        ("a route read that raises", {}, {"route_error": True}, "BLOCKED", "gateway_unavailable"),
        (
            "a route read answered 500",
            {},
            {"route": sd.SmokeAnswer(500)},
            "BLOCKED",
            "gateway_unavailable",
        ),
        (
            "a route read answered 599",
            {},
            {"route": sd.SmokeAnswer(599)},
            "BLOCKED",
            "gateway_unavailable",
        ),
        (
            "a route read refused (401)",
            {},
            {"route": sd.SmokeAnswer(401)},
            "REFUSED",
            "gateway_route_unverified",
        ),
        (
            "a route read answered 499",
            {},
            {"route": sd.SmokeAnswer(499)},
            "REFUSED",
            "gateway_route_unverified",
        ),
        (
            "a route read answered 201",
            {},
            {"route": sd.SmokeAnswer(201)},
            "REFUSED",
            "gateway_route_unverified",
        ),
        (
            "a binding routed to an adapter loaded beside the base (fault 10: unrecorded route accepted)",
            {},
            {"route": good_route(routed_model="openai/acme-adapter-1")},
            "REFUSED",
            "binding_not_recorded_version",
        ),
        (
            "an engine whose base is not what the binding routes to",
            {},
            {"served": "Acme/Other"},
            "REFUSED",
            "binding_not_recorded_version",
        ),
        (
            "a binding routed to the base without the provider prefix",
            {},
            {"route": good_route(routed_model=SERVED)},
            "REFUSED",
            "binding_not_recorded_version",
        ),
        (
            "a binding routed to another address",
            {},
            {"route": good_route(routed_api_base="http://10.9.9.9:8000/v1")},
            "REFUSED",
            "binding_not_recorded_version",
        ),
        (
            "a record that names no route",
            {},
            {"route": sd.SmokeAnswer(200)},
            "REFUSED",
            "binding_not_recorded_version",
        ),
        (
            "a route differing only in case",
            {},
            {"route": good_route(routed_model=f"openai/{SERVED}".lower())},
            "REFUSED",
            "binding_not_recorded_version",
        ),
        (
            "an address differing only in case",
            {},
            {"route": good_route(routed_api_base=API_BASE.lower())},
            "REFUSED",
            "binding_not_recorded_version",
        ),
    ]
    for label, store_over, run_over, status, code in early:
        store = FakeStore(**store_over)
        if run_over.pop("_engine_key_ref", "keep") is None:
            store.deployment_row.engine_key_ref = None
        outcome, seen = run_stage(store, **run_over)
        check(
            f"A: {label} -> {status} {code}, nothing written, no smoke",
            (outcome.status, outcome.code) == (status, code)
            and not outcome.ok
            and store.writes() == []
            and seen["chat"] == []
            and outcome.staging_id is None
            and outcome.alias == ALIAS
            and outcome.gateway_model_id == (MODEL_ID if status == "BLOCKED" else None),
        )
    store = FakeStore()
    _, seen = run_stage(store)
    check(
        "A: the route is read for the binding's gateway model id with the management key, before the staging is written",
        seen["route"] == [("https://gw.example", MODEL_ID, MGMT_KEY)]
        and store.names().index("connection") < store.names().index("create"),
    )

    for label, store_over, run_over, state, code in ends:
        store = FakeStore(**store_over)
        if run_over.pop("_engine_key_ref", "keep") is None:
            store.deployment_row.engine_key_ref = None
        outcome, seen = run_stage(store, **run_over)
        check(
            f"A: {label} -> {state.upper()} {code}, the staging ended {state}, never qualified",
            (outcome.status, outcome.code) == (state.upper(), code)
            and not outcome.ok
            and store.ended() == {"observed": "staging", "state": state, "failure_code": code}
            and "qualify" not in store.names()
            and outcome.staging_id == str(store.staging),
        )
    _, seen = run_stage(FakeStore(), answer=sd.SmokeAnswer(500))
    check("A: a 5xx smoke never runs the tool round trip", seen["probe"] == [])
    outcome, _ = run_stage(
        FakeStore(), report=SimpleNamespace(ok=False, code="tool_call_truncated")
    )
    check(
        "A: a failed tool round trip carries the probe's code as cause",
        outcome.cause == "tool_call_truncated",
    )
    outcome, _ = run_stage(FakeStore(), probe_error=True)
    check("A: a tool round trip that cannot run says so", outcome.cause == "tool_call_probe_error")

    # FTF-1008-P2-F2 (S1): the whole stage within STAGE_DEADLINE_S, under the interrupt bound
    check(
        "A: a stage's budget plus the tool-call round trip's three bounded exchanges (3 x 120 s) stays under the interrupt bound",
        sd.STAGE_DEADLINE_S == 1200.0
        and sd.STAGE_DEADLINE_S + 3 * 120 < sd.STAGE_INTERRUPT_AFTER.total_seconds(),
    )
    over_budget = sd.STAGE_DEADLINE_S + 1
    for step, written in (("engine", False), ("route", False), ("chat", True), ("probe", True)):
        store = FakeStore()
        now = [0.0]
        outcome, seen = run_stage(
            store, clock=lambda now=now: now[0], now=now, drip=(step,), drip_s=over_budget
        )
        check(
            f"A: a {step} call that drips past the stage's deadline ends BLOCKED gateway_unavailable (stage_deadline_exceeded), never qualified ({outcome.to_dict()})",
            (outcome.status, outcome.code, outcome.cause)
            == ("BLOCKED", "gateway_unavailable", "stage_deadline_exceeded")
            and "qualify" not in store.names()
            and ("create" in store.names()) == written
            and (
                store.ended()
                == {
                    "observed": "staging",
                    "state": "blocked",
                    "failure_code": "gateway_unavailable",
                }
                if written
                else True
            ),
        )
        check(
            f"A: after the {step} call ran over, no further call is made",
            {
                "engine": seen["route"] == [],
                "route": seen["chat"] == [],
                "chat": seen["probe"] == [],
                "probe": True,
            }[step],
        )
    now = [0.0]

    class SlowWrite(FakeStore):
        def create(self, deployment_id: Any, binding_id: Any) -> Any:
            now[0] += over_budget  # the database write itself runs past the deadline
            return super().create(deployment_id, binding_id)

    store = SlowWrite()
    outcome, seen = run_stage(store, clock=lambda: now[0], now=now)
    check(
        f"A: a stage that ran over while its row was written ends BLOCKED before the smoke ({outcome.to_dict()})",
        outcome.cause == "stage_deadline_exceeded"
        and seen["chat"] == []
        and store.ended()
        == {"observed": "staging", "state": "blocked", "failure_code": "gateway_unavailable"},
    )
    store = FakeStore()
    now = [0.0]
    outcome, _ = run_stage(
        store, clock=lambda now=now: now[0], now=now, drip=("chat",), drip_s=sd.STAGE_DEADLINE_S
    )
    check(
        "A: a stage exactly at its deadline is not over it (it qualifies)",
        outcome.status == "QUALIFIED",
    )
    store = FakeStore()
    started: list[float] = []

    def clock() -> float:
        started.append(1.0)
        return 1000.0 + (sd.STAGE_DEADLINE_S + 1 if len(started) > 1 else 0.0)

    outcome, _ = run_stage(store, clock=clock)
    check(
        "A: the deadline is measured from the stage's start (a clock that jumps after the start ends it)",
        outcome.cause == "stage_deadline_exceeded" and store.writes() == [],
    )

    store = FakeStore()
    outcome = sd.unstage(store=store, project_id=store.project, staging_id=store.staging)
    check(
        "A: unstage withdraws that staging in that project and answers WITHDRAWN",
        outcome.ok
        and outcome.to_dict() == {"status": "WITHDRAWN", "staging_id": str(store.staging)}
        and store.calls == [("withdraw", (store.project, store.staging, sd.STAGE_INTERRUPT_AFTER))],
    )
    check(
        "A: a stage's interruption bound is longer than any one stage (30 minutes)",
        sd.STAGE_INTERRUPT_AFTER == timedelta(minutes=30),
    )
    store = FakeStore(withdraw_answer=True)
    outcome = sd.unstage(
        store=store, project_id=store.project, staging_id=store.staging,
        interrupt_after=timedelta(seconds=5),
    )  # fmt: skip
    check(
        "A: unstage of a staging a stage left behind answers INTERRUPTED stage_interrupted, ok, with the bound asked",
        outcome.ok
        and outcome.to_dict()
        == {"status": "INTERRUPTED", "code": "stage_interrupted", "staging_id": str(store.staging)}
        and store.calls == [("withdraw", (store.project, store.staging, timedelta(seconds=5)))],
    )
    check(
        "A: only QUALIFIED, WITHDRAWN and INTERRUPTED are ok",
        [
            sd.StagingOutcome(s).ok
            for s in (
                "QUALIFIED",
                "WITHDRAWN",
                "INTERRUPTED",
                "FAILED",
                "BLOCKED",
                "REFUSED",
                "qualified",
            )
        ]
        == [True, True, True, False, False, False, False],
    )


# --- B ---------------------------------------------------------------------------------------------


def recorder(*answers: tuple[int, dict[str, str], bytes]) -> tuple[Any, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    queue = list(answers)

    def http(method: str, url: str, *, headers: dict[str, str], body: bytes | None = None) -> Any:
        calls.append({"method": method, "url": url, "headers": headers, "body": body})
        return queue.pop(0)

    return http, calls


HEADERS = {
    "x-litellm-model-id": MODEL_ID,
    "X-LiteLLM-Model-Api-Base": API_BASE,
    "x-litellm-attempted-fallbacks": "0",
}


def info(entry: Any) -> bytes:
    return json.dumps({"data": [entry]}).encode()


COMPLETION = json.dumps(
    {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}]}
).encode()


def completion_of_size(size: int) -> bytes:
    """A completion whose JSON is exactly `size` bytes."""
    empty = len(json.dumps({"choices": [{"message": {"role": "assistant", "content": ""}}]}))
    body = json.dumps(
        {"choices": [{"message": {"role": "assistant", "content": "o" * (size - empty)}}]}
    ).encode()
    assert len(body) == size
    return body


ROUTE_URL = f"https://gw.example/model/info?litellm_model_id={MODEL_ID}"
ENTRY = {
    "model_info": {"id": MODEL_ID},
    "litellm_params": {"model": f"openai/{SERVED}", "api_base": API_BASE},
}


def part_b_gateway_chat() -> None:
    http, calls = recorder((200, HEADERS, COMPLETION), (200, {}, info(ENTRY)))
    answer = sd.gateway_chat(http, "https://gw.example/", MODEL_ID, "k", "nonce-9")
    body = json.loads(calls[0]["body"])
    check(
        f"B: the smoke is one POST to the gateway's chat route for the gateway model id, uncached, tagged, bounded ({calls[0]['url']})",
        calls[0]["method"] == "POST"
        and calls[0]["url"] == "https://gw.example/v1/chat/completions"
        and body["model"] == MODEL_ID
        and body["cache"] == {"no-cache": True}
        and calls[0]["headers"]["Cache-Control"] == "no-cache"
        and calls[0]["headers"]["Authorization"] == "Bearer k"
        and body["user"] == sd.SMOKE_TAG
        and body["metadata"] == {"tags": [sd.SMOKE_TAG]}
        and "nonce-9" in body["messages"][0]["content"]
        and len(body["messages"]) == 1
        and "tools" not in body,
    )
    check(
        "B: then the gateway's record of that id, with the same key",
        calls[1]["method"] == "GET"
        and calls[1]["url"] == f"https://gw.example/model/info?litellm_model_id={MODEL_ID}"
        and calls[1]["headers"]["Authorization"] == "Bearer k"
        and len(calls) == 2,
    )
    check(
        f"B: the answer reads the answering entry, backend and fallbacks from the gateway's headers (any case) and the entry's route ({answer})",
        answer == good_answer() and sd.answered_by_deployment(answer, MODEL_ID, SERVED, API_BASE),
    )
    http, calls = recorder((200, HEADERS, COMPLETION), (200, {}, info(ENTRY)))
    sd.gateway_chat(http, "https://gw.example", "sovra id/1", "k", "n")
    check(
        "B: the record read url-encodes the id",
        calls[1]["url"] == "https://gw.example/model/info?litellm_model_id=sovra+id%2F1",
    )
    for label, answers, expected in (
        (
            "a refused chat call answers its status, no record read",
            [(429, HEADERS, b"{}")],
            sd.SmokeAnswer(429),
        ),
        ("a call that could not be made answers 0", [(0, {}, b"")], sd.SmokeAnswer(0)),
        (
            "an oversized answer answers its status only",
            [(200, HEADERS, b"x" * (64 * 1024 + 1))],
            sd.SmokeAnswer(200),
        ),
        (
            "an answer of exactly the bound is read",
            [(200, HEADERS, completion_of_size(64 * 1024)), (200, {}, info(ENTRY))],
            good_answer(),
        ),
        (
            "a record read that fails answers its status",
            [(200, HEADERS, COMPLETION), (502, {}, b"")],
            sd.SmokeAnswer(502),
        ),
        (
            "a record that is not JSON keeps only the headers",
            [(200, HEADERS, COMPLETION), (200, {}, b"<html>")],
            good_answer(routed_model=None, routed_api_base=None),
        ),
        (
            "a record of two entries keeps only the headers",
            [(200, HEADERS, COMPLETION), (200, {}, json.dumps({"data": [ENTRY, ENTRY]}).encode())],
            good_answer(routed_model=None, routed_api_base=None),
        ),
        (
            "a record of another id keeps only the headers",
            [(200, HEADERS, COMPLETION), (200, {}, info({**ENTRY, "model_info": {"id": "other"}}))],
            good_answer(routed_model=None, routed_api_base=None),
        ),
        (
            "a record without params keeps only the headers",
            [(200, HEADERS, COMPLETION), (200, {}, info({"model_info": {"id": MODEL_ID}}))],
            good_answer(routed_model=None, routed_api_base=None),
        ),
        (
            "a record whose route is not text is no route",
            [
                (200, HEADERS, COMPLETION),
                (200, {}, info({**ENTRY, "litellm_params": {"model": 7, "api_base": ["x"]}})),
            ],
            good_answer(routed_model=None, routed_api_base=None),
        ),
        (
            "duplicated headers name nobody",
            [
                (200, {**HEADERS, "X-LITELLM-MODEL-ID": MODEL_ID}, COMPLETION),
                (200, {}, info(ENTRY)),
            ],
            good_answer(answered_id=None),
        ),
        (
            "missing headers name nobody",
            [(200, {}, COMPLETION), (200, {}, info(ENTRY))],
            good_answer(answered_id=None, answered_api_base=None, fallbacks=None),
        ),
    ):
        http, calls = recorder(*answers)
        got = sd.gateway_chat(http, "https://gw.example", MODEL_ID, "k", "n")
        check(f"B: {label} ({got})", got == expected and len(calls) == len(answers))
    for label, body in (
        ("an answer with no choices", json.dumps({"choices": []}).encode()),
        (
            "an answer without choices",
            json.dumps({"id": "x", "object": "chat.completion"}).encode(),
        ),
        (
            "choices that are not a list",
            json.dumps({"choices": {"message": {"role": "assistant"}}}).encode(),
        ),
        (
            "a choice without a message",
            json.dumps({"choices": [{"index": 0, "finish_reason": "stop"}]}).encode(),
        ),
        ("a choice that is not an object", json.dumps({"choices": ["ok"]}).encode()),
        ("a message that is not an object", json.dumps({"choices": [{"message": "ok"}]}).encode()),
        (
            "a message from another role",
            json.dumps({"choices": [{"message": {"role": "user", "content": "ok"}}]}).encode(),
        ),
        (
            "a role that only resembles assistant",
            json.dumps(
                {"choices": [{"message": {"role": "Assistant ", "content": "ok"}}]}
            ).encode(),
        ),
        (
            "an assistant message with null content",
            json.dumps({"choices": [{"message": {"role": "assistant", "content": None}}]}).encode(),
        ),
        (
            "an assistant message with empty content",
            json.dumps({"choices": [{"message": {"role": "assistant", "content": ""}}]}).encode(),
        ),
        (
            "an assistant message with blank content",
            json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": " \n\t"}}]}
            ).encode(),
        ),
        (
            "an assistant message without content",
            json.dumps({"choices": [{"message": {"role": "assistant"}}]}).encode(),
        ),
        (
            "an assistant message whose content is a list",
            json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": ["ok"]}}]}
            ).encode(),
        ),
        ("an answer that is not JSON", b"ok"),
        (
            "an assistant message of whitespace only",
            json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": "\u2003\u00a0"}}]}
            ).encode(),
        ),
        ("an answer that is a JSON list", b"[]"),
        ("an answer that is not UTF-8", b"\xff\xfe"),
    ):
        http, _ = recorder((200, HEADERS, body), (200, {}, info(ENTRY)))
        got = sd.gateway_chat(http, "https://gw.example", MODEL_ID, "k", "n")
        check(f"B: {label} is no completion ({got.completed})", got == good_answer(completed=False))
    for field in ("answered_id", "answered_api_base", "routed_model", "routed_api_base"):
        value = getattr(good_answer(), field)
        for variant in (value.lower(), value.upper(), f" {value}", f"{value} "):
            check(
                f"B: answered_by_deployment refuses {field} differing only in case or space ({variant!r})",
                not sd.answered_by_deployment(
                    good_answer(**{field: variant}), MODEL_ID, SERVED, API_BASE
                ),
            )
    check(
        "B: answered_by_deployment refuses a fallbacks count that only looks like zero",
        not sd.answered_by_deployment(good_answer(fallbacks=" 0"), MODEL_ID, SERVED, API_BASE),
    )
    exactly = good_answer(answered_api_base=API_BASE + "/")
    check(
        "B: answered_by_deployment requires the exact backend, the entry, no fallback and the routed served model",
        not sd.answered_by_deployment(exactly, MODEL_ID, SERVED, API_BASE)
        and not sd.answered_by_deployment(good_answer(), MODEL_ID, "other", API_BASE)
        and not sd.answered_by_deployment(good_answer(), "other", SERVED, API_BASE)
        and not sd.answered_by_deployment(good_answer(), MODEL_ID, SERVED, "http://x/v1"),
    )


def part_b2_route() -> None:
    http, calls = recorder((200, {}, info(ENTRY)))
    got = sd.gateway_route(http, "https://gw.example/", MODEL_ID, "k")
    check(
        f"B: gateway_route reads the gateway's record of exactly that id with the key ({got})",
        got == good_route()
        and calls
        == [
            {
                "method": "GET",
                "url": ROUTE_URL,
                "headers": {"Authorization": "Bearer k", "Content-Type": "application/json"},
                "body": None,
            }
        ],
    )
    route_cases: list[tuple[str, tuple[int, dict[str, str], bytes], sd.SmokeAnswer]] = [
        ("a refused read answers its status", (403, {}, b""), sd.SmokeAnswer(403)),
        ("a read that could not be made answers 0", (0, {}, b""), sd.SmokeAnswer(0)),
        ("a record that is not JSON names no route", (200, {}, b"<html>"), sd.SmokeAnswer(200)),
        (
            "a record of another id names no route",
            (200, {}, info({**ENTRY, "model_info": {"id": "x"}})),
            sd.SmokeAnswer(200),
        ),
        (
            "an empty record names no route",
            (200, {}, json.dumps({"data": []}).encode()),
            sd.SmokeAnswer(200),
        ),
    ]
    for label, answer, expected in route_cases:
        http, _ = recorder(answer)
        got = sd.gateway_route(http, "https://gw.example", MODEL_ID, "k")
        check(f"B: gateway_route -- {label} ({got})", got == expected)
    check(
        "B: routes_to_recorded_version requires openai/<the engine's base> at the deployment's address, exactly",
        sd.routes_to_recorded_version(good_route(), SERVED, API_BASE)
        and not sd.routes_to_recorded_version(good_route(), "Acme/Adapter", API_BASE)
        and not sd.routes_to_recorded_version(good_route(), SERVED, API_BASE + "/")
        and not sd.routes_to_recorded_version(sd.SmokeAnswer(200), SERVED, API_BASE),
    )


def part_b3_probe() -> None:
    def run(statuses: list[int], ok: bool, code: str) -> tuple[sd.ProbeOutcome, list[Any]]:
        sent: list[Any] = []
        answers = iter(statuses)

        def http(method: str, url: str, **fields: Any) -> tuple[int, bytes]:
            sent.append((method, url, fields))
            return next(answers), b"{}"

        class Check:
            def __init__(self, *, http: Any) -> None:
                self.http = http

            def check_gateway(self, *, base_url: str, model: str, api_key: str) -> Any:
                sent.append(("args", base_url, model, api_key))
                for _ in statuses:
                    got = self.http(
                        "POST", f"{base_url}/v1/chat/completions", headers={"a": "b"}, body=b"x"
                    )
                    sent.append(("answer", got))
                return SimpleNamespace(ok=ok, code=code)

        outcome = sd.probe_gateway(Check, http, "https://gw", MODEL_ID, "k")
        return outcome, sent

    outcome, sent = run([200, 200, 200], True, "compatible")
    check(
        f"B: probe_gateway passes the round trip through the transport unchanged ({outcome})",
        outcome == sd.ProbeOutcome(True, "compatible", False)
        and sent[0] == ("args", "https://gw", MODEL_ID, "k")
        and sent[1]
        == ("POST", "https://gw/v1/chat/completions", {"headers": {"a": "b"}, "body": b"x"})
        and sent[2] == ("answer", (200, b"{}")),
    )
    for statuses, code, unavailable, label in (
        ([200, 503], "tool_call_request_failed", True, "a 503 on the request it stopped on"),
        ([0], "tool_call_request_failed", True, "no answer on the request it stopped on"),
        ([200, 200, 500], "tool_call_request_failed", True, "a 500 on the last request"),
        ([599], "tool_call_request_failed", True, "a 599"),
        ([499], "tool_call_request_failed", False, "a 499 (an answer, not an outage)"),
        ([401], "tool_call_request_failed", False, "a refused key"),
        ([503, 200], "tool_call_in_text", False, "an earlier 5xx, then a wrong answer"),
        ([200], "tool_call_in_text", False, "a wrong answer"),
        ([500], "tool_call_not_issued", False, "a 5xx with another refusal code"),
        (
            [503],
            "Tool_Call_Request_Failed ",
            False,
            "a 5xx with a code that only resembles a failed request",
        ),
    ):
        outcome, _ = run(statuses, False, code)
        check(
            f"B: probe_gateway -- {label}: unavailable {unavailable} ({outcome})",
            outcome == sd.ProbeOutcome(False, code, unavailable),
        )
    outcome, _ = run([500, 200, 200], True, "compatible")
    check(
        "B: probe_gateway -- a passed round trip is never unavailable",
        outcome == sd.ProbeOutcome(True, "compatible", False),
    )
    outcome, _ = run([], False, "tool_call_request_failed")
    check(
        "B: probe_gateway -- a refusal before any request counts as no answer",
        outcome.unavailable is True,
    )


# --- C ---------------------------------------------------------------------------------------------


def part_c_evidence() -> None:
    base = {
        "deployment_id": "d", "serving_config_sha256": "s", "gateway_model_id": "g", "alias": "a",
        "nonce": "n", "answered_by": "b", "tool_calls": "t",
    }  # fmt: skip
    digest = sd.evidence_sha256(**base)
    import hashlib

    canonical = json.dumps(base, sort_keys=True, separators=(",", ":")).encode()
    check(
        "C: the evidence digest is the SHA-256 of the canonical JSON",
        digest == hashlib.sha256(canonical).hexdigest(),
    )
    for field in base:
        changed = sd.evidence_sha256(**{**base, field: base[field] + "x"})
        check(f"C: the evidence binds {field}", changed != digest)


# --- D ---------------------------------------------------------------------------------------------


def staged(d: Any, b: Any, **over: Any) -> Any:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(), "state": "staging", "serving_deployment_id": d.id,
        "gateway_alias_binding_id": b.id, "model_version_id": d.model_version_id,
        "serving_config_sha256": d.serving_config_sha256, "weights_digest": d.weights_digest,
        "serving_provider": d.serving_provider, "vllm_version": d.vllm_version,
        "engine_key_ref": d.engine_key_ref, "alias": b.alias, "gateway_model_id": b.gateway_model_id,
        "project_id": d.project_id,
    }  # fmt: skip
    fields.update(over)
    return SimpleNamespace(**fields)


def part_d_qualify() -> None:
    d = p1.deployment()
    b = p1.binding(d.id)
    gate_calls: list[Any] = []

    def gate_ok(session: Any) -> None:
        gate_calls.append(session)

    def gate_refuses(code: str) -> Any:
        def gate(session: Any) -> None:
            gate_calls.append(session)
            raise ServingDeploymentError(code)

        return gate

    session = Session()
    s = staged(d, b)
    with doubles([Result(s), Result(d), Result(b), Result(rowcount=1)]) as (ran, audits):
        got = ds.qualify_staging(
            session, CTX, ACTOR, staging_id=s.id, smoke_evidence_sha256=SMOKE, gate=gate_ok
        )
    sql = [render(st) for _o, st in ran]
    check(
        "D: nothing drifted and the gate passes -> qualified with the evidence (None returned)",
        got is None
        and "SET state='qualified'" in sql[3].replace(" = ", "=")
        and f"smoke_evidence_sha256='{SMOKE}'" in sql[3].replace(" = ", "=")
        and "deployment_stagings.state = 'staging'" in sql[3]
        and [a["action"] for a in audits] == ["deployment_staging.qualified"],
    )
    check(
        "D: the staging is locked FOR UPDATE, the deployment FOR SHARE, the binding re-read without a lock, all in this organization",
        sql[0].rstrip().endswith("FOR UPDATE")
        and sql[1].rstrip().endswith("FOR SHARE")
        and " FOR " not in sql[2]
        and f"serving_deployments.id = '{d.id}'" in sql[1]
        and f"gateway_alias_bindings.id = '{b.id}'" in sql[2]
        and all(o == ORG for o, _ in ran)
        and all(f"organization_id = '{ORG}'" in q for q in sql),
    )
    check("D: the gate runs in the same session", gate_calls == [session])
    cases: list[tuple[str, list[Any], Any, str]] = [
        (
            "the deployment no longer ready",
            [deployment_ready := None],
            gate_ok,
            "deployment_not_ready",
        ),
        (
            "the deployment's config changed",
            [SimpleNamespace(**{**vars(d), "serving_config_sha256": "9" * 64})],
            gate_ok,
            "deployment_identity_changed",
        ),
        (
            "the binding unregistered",
            [d, SimpleNamespace(**{**vars(b), "state": "unregistered"})],
            gate_ok,
            "binding_not_registered",
        ),
        (
            "the binding's gateway model changed",
            [d, SimpleNamespace(**{**vars(b), "gateway_model_id": "sovra-x"})],
            gate_ok,
            "binding_identity_changed",
        ),
    ]
    del deployment_ready
    for label, answers, gate, code in cases:
        gate_calls.clear()
        s = staged(d, b)
        with doubles([Result(s), *(Result(a) for a in answers), Result(rowcount=1)]) as (
            ran,
            audits,
        ):
            got = ds.qualify_staging(
                Session(), CTX, ACTOR, staging_id=s.id, smoke_evidence_sha256=SMOKE, gate=gate
            )
        update = render(ran[-1][1]).replace(" = ", "=")
        check(
            f"D: {label} -> failed {code}, the gate never runs",
            got == code
            and f"failure_code='{code}'" in update
            and "SET state='failed'" in update
            and "smoke_evidence_sha256" not in update
            and gate_calls == []
            and [a["action"] for a in audits] == ["deployment_staging.failed"],
        )
    for code in (
        "license_not_accepted",
        "model_version_not_approved",
        "artifact_not_usable",
        "adapter_not_approved",
    ):
        s = staged(d, b)
        with doubles([Result(s), Result(d), Result(b), Result(rowcount=1)]) as (ran, _audits):
            got = ds.qualify_staging(
                Session(),
                CTX,
                ACTOR,
                staging_id=s.id,
                smoke_evidence_sha256=SMOKE,
                gate=gate_refuses(code),
            )
        update = render(ran[-1][1]).replace(" = ", "=")
        check(
            f"D: the gate refusing at commit ({code}) -> failed with its code, never qualified",
            got == code and f"failure_code='{code}'" in update and "qualified" not in update,
        )
    with doubles([Result(None)]) as (ran, _audits):
        got = p1.code_of(
            ds.qualify_staging,
            Session(),
            CTX,
            ACTOR,
            staging_id=uuid.uuid4(),
            smoke_evidence_sha256=SMOKE,
            gate=gate_ok,
        )
    check(
        "D: an unknown staging is not_found, nothing else runs",
        got == "not_found" and len(ran) == 1,
    )
    for state in ("created", "qualified", "failed", "Staging"):
        with doubles([Result(staged(d, b, state=state))]) as (ran, _audits):
            got = p1.code_of(
                ds.qualify_staging,
                Session(),
                CTX,
                ACTOR,
                staging_id=uuid.uuid4(),
                smoke_evidence_sha256=SMOKE,
                gate=gate_ok,
            )
        check(
            f"D: a staging in state {state!r} is state_changed, nothing else runs",
            got == "state_changed" and len(ran) == 1,
        )
    with doubles([Result(rowcount=0), Result(None)]) as (ran, _audits):
        got = p1.code_of(
            ds.transition_staging,
            Session(),
            CTX,
            ACTOR,
            staging_id=uuid.uuid4(),
            observed="qualified",
            state="withdrawn",
        )
    check(
        "D: a transition of an id this organization does not hold is not_found",
        got == "not_found" and len(ran) == 2,
    )
    s = staged(d, b, state="qualified")
    with doubles([Result(s), Result(d), Result(b)]) as (ran, _audits):
        got = ds.staging_still_valid(Session(), CTX, s.id)
    check(
        "D: the validity read (P1) takes no lock",
        got == (True, None) and not any("FOR " in render(st) for _o, st in ran),
    )


# --- E ---------------------------------------------------------------------------------------------


def part_e_binding() -> None:
    called: list[str] = []
    saved = (gm.approve_for_serving, gm.approve_adapter_for_serving)

    def weights(code: str | None) -> Any:
        def approve(session: Any, context: Any, project_id: Any, version_id: Any) -> None:
            called.append("weights")
            if code:
                raise ServingDeploymentError(code)

        return approve

    def adapter(code: str | None) -> Any:
        def approve(
            session: Any, context: Any, project_id: Any, version_id: Any, *, approved_roots: Any
        ) -> None:
            called.append(f"adapter{approved_roots}")
            if code:
                raise ServingDeploymentError(code)

        return approve

    try:
        for label, w, a, expect_calls, expect in (
            ("weights pass", None, None, ["weights"], None),
            (
                "a weights refusal is the gate's own code",
                "license_not_accepted",
                None,
                ["weights"],
                "license_not_accepted",
            ),
            (
                "a role refusal is the gate's own code",
                "model_version_not_approved",
                None,
                ["weights"],
                "model_version_not_approved",
            ),
            (
                "an adapter is gated by the adapter gate",
                "not_weight_backed",
                None,
                ["weights", "adapter(PosixPath('/r'),)"],
                None,
            ),
            (
                "an adapter refusal is the adapter gate's code",
                "not_weight_backed",
                "adapter_not_approved",
                ["weights", "adapter(PosixPath('/r'),)"],
                "adapter_not_approved",
            ),
        ):
            called.clear()
            gm.approve_for_serving, gm.approve_adapter_for_serving = weights(w), adapter(a)
            try:
                gm.serving_gate(None, CTX, uuid.uuid4(), uuid.uuid4(), (Path("/r"),))
                got = None
            except ServingDeploymentError as exc:
                got = exc.code
            check(f"E: serving_gate -- {label}", got == expect and called == expect_calls)
        called.clear()
        resembling = ServingDeploymentError("not_weight_backed")
        resembling.code = "Not_Weight_Backed "

        def weights_resembling(
            session: Any, context: Any, project_id: Any, version_id: Any
        ) -> None:
            called.append("weights")
            raise resembling

        gm.approve_for_serving = weights_resembling
        try:
            gm.serving_gate(None, CTX, uuid.uuid4(), uuid.uuid4(), ())
            raised: ServingDeploymentError | None = None
        except ServingDeploymentError as exc:
            raised = exc
        check(
            "E: serving_gate -- a code that only resembles not_weight_backed is a refusal, never the adapter fallback",
            raised is resembling and called == ["weights"],
        )
    finally:
        gm.approve_for_serving, gm.approve_adapter_for_serving = saved

    ran: list[tuple[Any, Any]] = []
    queue: list[Any] = []

    class Rows:
        def __init__(self, value: Any) -> None:
            self.value = value

        def scalar_one_or_none(self) -> Any:
            return self.value

        def all(self) -> list[Any]:
            return []

    def execute(session: Any, organization_id: Any, statement: Any) -> Any:
        ran.append((organization_id, statement))
        return Rows(queue.pop(0) if queue else None)

    saved_execute = gm.execute_tenant_scoped
    gm.execute_tenant_scoped = execute
    project, version, artifact = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    try:
        queue[:] = [artifact]
        gm.lock_gate_rows(None, CTX, project, version)
        sql = [render(st) for _o, st in ran]
        check(
            "E: lock_gate_rows reads the version's artifact id in this organization and project, then locks the artifact and the active role rows FOR SHARE",
            len(sql) == 3
            and "FOR" not in sql[0]
            and f"model_versions.id = '{version}'" in sql[0]
            and f"model_versions.project_id = '{project}'" in sql[0]
            and sql[1].rstrip().endswith("FOR SHARE")
            and f"trainable_artifacts.id = '{artifact}'" in sql[1]
            and sql[2].rstrip().endswith("FOR SHARE")
            and f"model_role_assignments.model_version_id = '{version}'" in sql[2]
            and f"model_role_assignments.project_id = '{project}'" in sql[2]
            and "model_role_assignments.revoked_at IS NULL" in sql[2]
            and all(o == ORG for o, _ in ran)
            and all(f"organization_id = '{ORG}'" in q for q in sql),
        )
        ran.clear()
        queue[:] = [None]
        gm.lock_gate_rows(None, CTX, project, version)
        sql = [render(st) for _o, st in ran]
        check(
            "E: a version without an artifact locks only its role rows (the gate then refuses it)",
            len(sql) == 2
            and "model_role_assignments" in sql[1]
            and sql[1].rstrip().endswith("FOR SHARE"),
        )
    finally:
        gm.execute_tenant_scoped = saved_execute

    # SqlStagingStore over a fake tenant session
    sessions: list[Any] = []

    @contextlib.contextmanager
    def tenant_session(factory: Any, context: Any) -> Iterator[Any]:
        session = SimpleNamespace(tag=f"s{len(sessions)}", context=context)
        sessions.append(session)
        yield session

    order: list[str] = []
    patches = {
        "tenant_scoped_session_for": tenant_session,
        "lock_gate_rows": lambda session, context, p, v: order.append(
            f"lock:{session.tag}:{p == project}:{v == version}"
        ),
        "serving_gate": lambda session, context, p, v, roots: order.append(
            f"gate:{session.tag}:{roots}"
        ),
    }
    saved_attrs = {
        name: getattr(sdb, name)
        for name in (
            *patches,
            "qualify_staging",
            "staging_of",
            "transition_staging",
            "interrupt_staging",
        )
    }

    def qualify(
        session: Any,
        context: Any,
        actor: Any,
        *,
        staging_id: Any,
        smoke_evidence_sha256: Any,
        gate: Any,
    ) -> Any:
        order.append(f"qualify:{session.tag}")
        gate(session)
        return None

    for name, value in patches.items():
        setattr(sdb, name, value)
    sdb.qualify_staging = qualify
    try:
        store = sdb.SqlStagingStore(None, ORG, request_id="r", approved_roots=(Path("/r"),))
        got = store.qualify(
            uuid.uuid4(), smoke_evidence_sha256=SMOKE, project_id=project, model_version_id=version
        )
        check(
            f"E: qualify locks the gate's rows, then re-runs the gate, inside qualify_staging's ONE session ({order})",
            got is None
            and order == ["qualify:s0", "lock:s0:True:True", "gate:s0:(PosixPath('/r'),)"]
            and len(sessions) == 1,
        )
        transitions: list[Any] = []
        interrupts: list[Any] = []
        sdb.transition_staging = lambda session, context, actor, **f: transitions.append(f)
        sdb.interrupt_staging = lambda session, context, actor, **f: interrupts.append(f)
        other = uuid.uuid4()
        staging_id = uuid.uuid4()
        bound = timedelta(minutes=7)
        for label, row, expected in (
            ("an unknown staging", None, "not_found"),
            (
                "a staging of another project",
                SimpleNamespace(project_id=other, state="qualified"),
                "not_found",
            ),
            (
                "a stuck staging of another project",
                SimpleNamespace(project_id=other, state="staging"),
                "not_found",
            ),
        ):
            sdb.staging_of = lambda session, context, sid, _row=row: _row
            try:
                store.withdraw(project, staging_id, interrupt_after=bound)
                got = None
            except ds.DeploymentStagingError as exc:
                got = exc.code
            check(
                f"E: withdraw refuses {label} ({got})",
                got == expected and transitions == [] and interrupts == [],
            )
        sdb.staging_of = lambda session, context, sid: SimpleNamespace(
            project_id=project, state="qualified"
        )
        got = store.withdraw(project, staging_id, interrupt_after=bound)
        check(
            "E: withdraw moves this project's qualified staging qualified -> withdrawn",
            got is False
            and transitions
            == [{"staging_id": staging_id, "observed": "qualified", "state": "withdrawn"}]
            and interrupts == [],
        )
        for state in ("created", "staging"):
            transitions.clear()
            interrupts.clear()
            sdb.staging_of = lambda session, context, sid, _s=state: SimpleNamespace(
                project_id=project, state=_s
            )
            got = store.withdraw(project, staging_id, interrupt_after=bound)
            check(
                f"E: withdraw of a {state} staging interrupts it with the asked bound, never withdraws",
                got is True
                and interrupts == [{"staging_id": staging_id, "older_than": bound}]
                and transitions == [],
            )
        for state in ("failed", "blocked", "withdrawn", "Staging"):
            transitions.clear()
            interrupts.clear()
            sdb.staging_of = lambda session, context, sid, _s=state: SimpleNamespace(
                project_id=project, state=_s
            )
            store.withdraw(project, staging_id, interrupt_after=bound)
            check(
                f"E: withdraw of a {state!r} staging never interrupts it (the conditional qualified -> withdrawn decides)",
                interrupts == []
                and transitions
                == [{"staging_id": staging_id, "observed": "qualified", "state": "withdrawn"}],
            )
    finally:
        for name, value in saved_attrs.items():
            setattr(sdb, name, value)

    saved_fetch = sdb.gateway_fetch
    try:
        for error in (
            OutboundPolicyError("denied"),
            OutboundGuardError("guard"),
            HTTPException("dropped"),
        ):

            def fetch(*args: Any, _e: Exception = error, **kwargs: Any) -> Any:
                raise _e

            sdb.gateway_fetch = fetch
            got = sdb.gateway_http_with_headers(None)("POST", "https://gw", headers={})
            check(
                f"E: the smoke transport answers 0 when a call cannot be made ({type(error).__name__})",
                got == (0, {}, b""),
            )
        seen: list[Any] = []

        def fetch_ok(url: str, policy: Any, **kwargs: Any) -> Any:
            seen.append((url, policy, kwargs))
            return SimpleNamespace(status=201, headers={"a": "b"}, body=b"x")

        sdb.gateway_fetch = fetch_ok
        got = sdb.gateway_http_with_headers("POLICY")(
            "GET", "https://gw/x", headers={"h": "1"}, body=b"q"
        )
        check(
            "E: the smoke transport answers status, headers and body, under the connection's policy",
            got == (201, {"a": "b"}, b"x")
            and seen
            == [
                (
                    "https://gw/x",
                    "POLICY",
                    {
                        "method": "GET",
                        "headers": {"h": "1"},
                        "body": b"q",
                        "timeout": sdb.PROBE_TIMEOUT_S,
                    },
                )
            ],
        )
    finally:
        sdb.gateway_fetch = saved_fetch


# --- G ---------------------------------------------------------------------------------------------


def part_g_store() -> None:
    from sqlalchemy.exc import InterfaceError, OperationalError
    from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import StoreUnavailable

    sessions: list[Any] = []
    log: list[tuple[str, Any]] = []

    @contextlib.contextmanager
    def tenant_session(factory: Any, context: Any) -> Iterator[Any]:
        session = SimpleNamespace(tag=f"s{len(sessions)}", factory=factory, context=context)
        sessions.append(session)
        yield session

    names = (
        "tenant_scoped_session_for", "get_deployment", "_row", "binding_of", "get_connection",
        "serving_gate", "tool_calls_of", "create_staging", "transition_staging", "qualify_staging",
        "create_platform_engine", "install_tenant_pool_reset_guard", "sessionmaker",
    )  # fmt: skip
    saved = {name: getattr(sdb, name) for name in names}
    project, deployment_id, binding_id, version, staging_id = (uuid.uuid4() for _ in range(5))
    found_binding = SimpleNamespace(
        id=binding_id, deployment_id=deployment_id, connection_id=uuid.uuid4(), alias=ALIAS,
        gateway_model_id=MODEL_ID, state="registered",
    )  # fmt: skip
    found_connection = SimpleNamespace(
        id=uuid.uuid4(), base_url="https://gw", status="active", management_secret_ref="openbao://m"
    )

    def record(name: str, answer: Any = None) -> Any:
        def fn(session: Any, *args: Any, **kwargs: Any) -> Any:
            log.append((name, (session.tag, session.context, args, kwargs)))
            return answer(session, *args, **kwargs) if callable(answer) else answer

        return fn

    patches: dict[str, Any] = {
        "tenant_scoped_session_for": tenant_session,
        "get_deployment": record("get_deployment", "DEPLOYMENT"),
        "_row": lambda d: ("ROW", d),
        "binding_of": record("binding_of", (found_binding, 3.0)),
        "get_connection": record("get_connection", found_connection),
        "serving_gate": record("serving_gate"),
        "tool_calls_of": record("tool_calls_of", "verified"),
        "create_staging": record("create_staging", SimpleNamespace(id=staging_id)),
        "transition_staging": record("transition_staging"),
        "qualify_staging": record("qualify_staging", "license_not_accepted"),
    }
    try:
        for name, value in patches.items():
            setattr(sdb, name, value)
        store = sdb.SqlStagingStore(
            "FACTORY", ORG, request_id="req-9", approved_roots=(Path("/r"),)
        )
        ctx = TenantContext(organization_id=ORG)
        got = store.deployment(project, deployment_id)
        check(
            "G: deployment reads this project's deployment in this organization, as a plain row",
            got == ("ROW", "DEPLOYMENT")
            and log[-1] == ("get_deployment", ("s0", ctx, (ctx, project, deployment_id), {}))
            and sessions[-1].factory == "FACTORY",
        )
        got = store.binding(deployment_id, binding_id)
        check(
            f"G: binding reads that deployment's binding as a plain value ({got})",
            got
            == sdb.BindingRow(
                binding_id,
                deployment_id,
                found_binding.connection_id,
                ALIAS,
                MODEL_ID,
                "registered",
            )
            and log[-1][1][2] == (ctx, deployment_id, binding_id),
        )
        sdb.binding_of = record("binding_of", None)
        check("G: no such binding is None", store.binding(deployment_id, binding_id) is None)
        got = store.connection(found_connection.id)
        check(
            f"G: connection answers the connection's references, never a key ({got})",
            got == sdb.ConnectionValue(
                id=str(found_connection.id), base_url="https://gw", status="active",
                management_secret_ref="openbao://m",
            )
            and log[-1][1][2] == (ctx, found_connection.id),
        )  # fmt: skip
        store.gate(project, version)
        check(
            "G: gate runs the serving gate for that version with the approved roots",
            log[-1]
            == (
                "serving_gate",
                (sessions[-1].tag, ctx, (ctx, project, version, (Path("/r"),)), {}),
            ),
        )
        check(
            "G: tool_calls answers the deployment's own verdict (FTF-1006-P2b-A1: its compiled "
            "parser, asked by its id)",
            store.tool_calls(project, version) == "verified"
            and log[-1][1][2] == (ctx, project, version),
        )
        actor = ServingDeploymentActor(actor_type="worker", actor_id="staging", request_id="req-9")
        check(
            "G: create writes the staging for that deployment and binding as the staging worker, and answers its id",
            store.create(deployment_id, binding_id) == staging_id
            and log[-1][1][2:]
            == ((ctx, actor), {"deployment_id": deployment_id, "binding_id": binding_id}),
        )
        store.transition(
            staging_id, observed="staging", state="failed", failure_code="smoke_refused"
        )
        check(
            "G: transition moves that staging as asked",
            log[-1][1][2:]
            == (
                (ctx, actor),
                {
                    "staging_id": staging_id,
                    "observed": "staging",
                    "state": "failed",
                    "failure_code": "smoke_refused",
                },
            ),
        )
        got = store.qualify(
            staging_id, smoke_evidence_sha256=SMOKE, project_id=project, model_version_id=version
        )
        kwargs = log[-1][1][3]
        check(
            "G: qualify commits that staging with that evidence and answers qualify_staging's refusal",
            got == "license_not_accepted"
            and log[-1][1][2] == (ctx, actor)
            and kwargs["staging_id"] == staging_id
            and kwargs["smoke_evidence_sha256"] == SMOKE
            and callable(kwargs["gate"]),
        )
        check(
            "G: each call is its own tenant-scoped transaction",
            len(sessions) == 9 and all(x.context == ctx for x in sessions),
        )
        for error in (
            OperationalError("x", {}, Exception("down")),
            InterfaceError("x", {}, Exception("gone")),
        ):

            @contextlib.contextmanager
            def broken(factory: Any, context: Any, _e: Exception = error) -> Iterator[Any]:
                raise _e
                yield

            sdb.tenant_scoped_session_for = broken
            try:
                store.tool_calls(project, version)
                got = None
            except StoreUnavailable:
                got = "store_unavailable"
            check(
                f"G: a database that cannot be reached is StoreUnavailable ({type(error).__name__})",
                got == "store_unavailable",
            )
        try:
            sdb.SqlStagingStore.from_environment({}, ORG, request_id="r")
            got = None
        except ValueError as exc:
            got = str(exc)
        check(
            f"G: from_environment refuses without the database URL ({got})",
            got == f"{sdb.DATABASE_URL_ENV} is not set",
        )
        built: list[Any] = []

        def engine(url: str) -> str:
            built.append(("engine", url))
            return "ENGINE"

        def factory(bind: Any) -> str:
            built.append(("factory", bind))
            return "FACTORY2"

        sdb.create_platform_engine = engine
        sdb.install_tenant_pool_reset_guard = lambda engine: built.append(("guard", engine))
        sdb.sessionmaker = factory
        store = sdb.SqlStagingStore.from_environment(
            {sdb.DATABASE_URL_ENV: "postgresql://db"},
            ORG,
            request_id="req-7",
            approved_roots=(Path("/q"),),
        )
        check(
            "G: from_environment builds the platform engine with the tenant pool guard, for that organization, request and roots",
            built == [("engine", "postgresql://db"), ("guard", "ENGINE"), ("factory", "ENGINE")]
            and store._session_factory == "FACTORY2"
            and store._context == TenantContext(organization_id=ORG)
            and store._actor.request_id == "req-7"
            and store._approved_roots == (Path("/q"),),
        )
    finally:
        for name, value in saved.items():
            setattr(sdb, name, value)


# --- F ---------------------------------------------------------------------------------------------


def cli_run(argv: list[str], **options: Any) -> tuple[int, dict[str, Any]]:
    from workers.deploy import __main__ as cli

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = cli.main(argv, env={}, gateway_options=options)
    lines = [line for line in out.getvalue().splitlines() if line.strip()]
    return code, json.loads(lines[-1]) if lines else {}


def part_f_cli() -> None:
    from workers.deploy import __main__ as cli

    org, store = uuid.uuid4(), FakeStore()
    scope = ["--organization-id", str(org), "--project-id", str(store.project)]
    seen: list[Any] = []

    def chat(base: str, model: str, key: str, nonce: str) -> sd.SmokeAnswer:
        seen.append(nonce)
        return good_answer()

    options = {
        "staging_store": store,
        "policy": object(),
        "resolve": lambda ref: MGMT_KEY if ref == "openbao://mgmt" else ENGINE_KEY,
        "engine_models": lambda endpoint, key: SERVED,
        "gateway_chat": chat,
        "gateway_route": lambda base, model, key: good_route(),
        "gateway_probe": lambda base, model, key: SimpleNamespace(ok=True, code="verified"),
    }
    code, answer = cli_run(
        [
            "serving",
            "stage",
            *scope,
            "--deployment-id",
            str(store.deployment_id),
            "--binding-id",
            str(store.binding_id),
        ],
        **options,
    )
    check(
        f"F: `serving stage` stages the asked deployment and binding: QUALIFIED, exit 0 ({code}, {answer})",
        code == 0
        and answer.get("status") == "QUALIFIED"
        and store.calls[0] == ("deployment", (store.project, store.deployment_id)),
    )
    check(
        "F: each run smokes with a fresh 128-bit nonce",
        len(seen) == 1 and len(seen[0]) == 32 and int(seen[0], 16) >= 0,
    )
    cli_run(
        [
            "serving",
            "stage",
            *scope,
            "--deployment-id",
            str(store.deployment_id),
            "--binding-id",
            str(store.binding_id),
        ],
        **options,
    )
    check("F: two runs never share a nonce", len(seen) == 2 and seen[0] != seen[1])
    store.gate_error = "license_not_accepted"
    code, answer = cli_run(
        [
            "serving",
            "stage",
            *scope,
            "--deployment-id",
            str(store.deployment_id),
            "--binding-id",
            str(store.binding_id),
        ],
        **options,
    )
    check(
        f"F: a refused stage exits 3 with its code ({code}, {answer})",
        code == 3 and answer == {"status": "REFUSED", "code": "license_not_accepted"},
    )
    code, answer = cli_run(
        ["serving", "unstage", *scope, "--staging-id", str(store.staging)], **options
    )
    check(
        f"F: `serving unstage` withdraws the asked staging, exit 0 ({code}, {answer})",
        code == 0
        and answer == {"status": "WITHDRAWN", "staging_id": str(store.staging)}
        and store.calls[-1]
        == ("withdraw", (store.project, store.staging, sd.STAGE_INTERRUPT_AFTER)),
    )

    code, answer = cli_run(
        ["serving", "unstage", *scope, "--staging-id", str(store.staging)],
        **{**options, "staging_interrupt_after": timedelta(seconds=3)},
    )
    check(
        "F: a proof's harness may set the interruption bound (never the command line)",
        code == 0
        and store.calls[-1] == ("withdraw", (store.project, store.staging, timedelta(seconds=3))),
    )
    store.withdraw_answer = True
    code, answer = cli_run(
        ["serving", "unstage", *scope, "--staging-id", str(store.staging)], **options
    )
    check(
        f"F: `serving unstage` of a staging a stage left behind is INTERRUPTED, exit 0 ({code}, {answer})",
        code == 0
        and answer
        == {"status": "INTERRUPTED", "code": "stage_interrupted", "staging_id": str(store.staging)},
    )
    store.withdraw_answer = False
    code, _ = cli_run(
        ["serving", "unstage", *scope, "--staging-id", str(store.staging), "--older-than", "1"],
        **options,
    )
    check("F: the command line cannot set the interruption bound", code == cli.EXIT_USAGE)

    class Refusing(FakeStore):
        def __init__(self, error: Exception) -> None:
            super().__init__()
            self.error = error

        def withdraw(self, project_id: Any, staging_id: Any, *, interrupt_after: Any) -> bool:
            raise self.error

    from app.litellm.connection_crud import ConnectionNotFoundError

    for error, expected in (
        (
            ds.DeploymentStagingError("state_changed"),
            {"status": "BLOCKED", "code": "state_changed"},
        ),
        (ds.DeploymentStagingError("not_found"), {"status": "BLOCKED", "code": "not_found"}),
        (
            ServingDeploymentError("deployment_not_found"),
            {"status": "BLOCKED", "code": "deployment_not_found"},
        ),
        (ConnectionNotFoundError(), {"status": "BLOCKED", "code": "connection_not_found"}),
        (cli.StoreUnavailable(), {"status": "BLOCKED", "code": "store_unavailable"}),
    ):
        code, answer = cli_run(
            ["serving", "unstage", *scope, "--staging-id", str(uuid.uuid4())],
            **{**options, "staging_store": Refusing(error)},
        )
        check(
            f"F: {type(error).__name__} from the store -> exit 3, {expected} ({answer})",
            code == 3 and answer == expected,
        )
    for argv in (
        ["serving", "stage", *scope, "--deployment-id", str(uuid.uuid4())],
        ["serving", "unstage", *scope],
        [
            "serving",
            "stage",
            *scope,
            "--deployment-id",
            "not-a-uuid",
            "--binding-id",
            str(uuid.uuid4()),
        ],
    ):
        code, _ = cli_run(argv, **options)
        check(
            f"F: a malformed command is a usage error, nothing staged ({argv[1]} {argv[-2:]})",
            code == cli.EXIT_USAGE,
        )
    # the default gateway calls: the smoke over the connection policy's transport (with headers),
    # the tool round trip over the policy's gateway transport, both to the binding's model id
    import packages.litellm_client.gateway_model_registration as registration_module
    import workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation as tcv_module

    registration: Any = registration_module
    tcv: Any = tcv_module
    wired: list[Any] = []

    def smoke_http(
        method: str, url: str, *, headers: dict[str, str], body: bytes | None = None
    ) -> Any:
        wired.append(("smoke", method, url, headers.get("Authorization")))
        return (200, HEADERS, COMPLETION) if method == "POST" else (200, {}, info(ENTRY))

    class Probe:
        def __init__(self, *, http: Any) -> None:
            self.http = http

        def check_gateway(self, **kwargs: Any) -> Any:
            wired.append(("probe", kwargs))
            status, _ = self.http(
                "POST", "https://gw.example/v1/chat/completions", headers={}, body=b"{}"
            )
            if status != 200:  # the real check's refusal for a request not answered 200
                return SimpleNamespace(ok=False, code="tool_call_request_failed")
            return SimpleNamespace(ok=True, code="verified")

    saved_wiring = (
        registration.gateway_http,
        sdb.gateway_http_with_headers,
        tcv.ToolCallCompatibility,
    )

    probe_status = [200]

    def policy_http(policy: Any) -> Any:
        def http(method: str, url: str, **fields: Any) -> tuple[int, bytes]:
            wired.append(("probe_http", policy, method, url))
            return probe_status[0], b"{}"

        return http

    registration.gateway_http = policy_http

    def smoke_transport(policy: Any) -> Any:
        wired.append(("smoke_policy", policy))
        return smoke_http

    sdb.gateway_http_with_headers = smoke_transport
    tcv.ToolCallCompatibility = Probe
    try:
        store = FakeStore()
        defaults = {
            k: v
            for k, v in options.items()
            if k not in ("gateway_chat", "gateway_route", "gateway_probe")
        }
        code, answer = cli_run(
            [
                "serving",
                "stage",
                *scope,
                "--deployment-id",
                str(store.deployment_id),
                "--binding-id",
                str(store.binding_id),
            ],
            **{**defaults, "staging_store": store, "policy": "POLICY"},
        )
        # FTF-1008-P2-F2 (R1) on the command's own probe: the policy transport finds the gateway
        # out on the tool-call round trip -- blocked, never a tool-call verdict
        outages: list[tuple[int, int, dict[str, Any]]] = []
        for status in (503, 0, 404):
            probe_status[0] = status
            outage_store = FakeStore()
            outage_code, outage_answer = cli_run(
                [
                    "serving", "stage", *scope, "--deployment-id", str(outage_store.deployment_id),
                    "--binding-id", str(outage_store.binding_id),
                ],
                **{**defaults, "staging_store": outage_store, "policy": "POLICY"},
            )  # fmt: skip
            outages.append((status, outage_code, outage_answer))
    finally:
        registration.gateway_http, sdb.gateway_http_with_headers, tcv.ToolCallCompatibility = (
            saved_wiring
        )
    check(
        f"F: the default smoke goes over the connection policy's transport to the gateway model id, with the management key ({code}, {wired[:3]})",
        code == 0
        and ("smoke_policy", "POLICY") in wired
        and ("smoke", "POST", "https://gw.example/v1/chat/completions", f"Bearer {MGMT_KEY}")
        in wired
        and wired.index(("smoke", "GET", ROUTE_URL, f"Bearer {MGMT_KEY}"))
        < wired.index(
            ("smoke", "POST", "https://gw.example/v1/chat/completions", f"Bearer {MGMT_KEY}")
        ),
    )
    check(
        "F: the default tool round trip goes over the policy's gateway transport, to the gateway model id, with the management key",
        ("probe_http", "POLICY", "POST", "https://gw.example/v1/chat/completions") in wired
        and ("probe", {"base_url": "https://gw.example", "model": MODEL_ID, "api_key": MGMT_KEY})
        in wired,
    )
    for status, outage_code, outage_answer in outages:
        blocked = status != 404
        check(
            f"F: `serving stage`'s own tool-call probe answered {status} ends {'BLOCKED gateway_unavailable' if blocked else 'FAILED smoke_tool_call_unverified'} ({outage_code}, {outage_answer})",
            outage_code == 3
            and outage_answer.get("status") == ("BLOCKED" if blocked else "FAILED")
            and outage_answer.get("code")
            == ("gateway_unavailable" if blocked else "smoke_tool_call_unverified")
            and outage_answer.get("cause") == "tool_call_request_failed",
        )
    parsed = cli._parser().parse_args(
        [
            "serving",
            "register",
            *scope,
            "--deployment-id",
            "d",
            "--connection-id",
            "c",
            "--alias",
            "a",
        ]
    )
    check("F: other serving commands are not staging commands", not vars(parsed).get("staging"))
    check(
        "F: the adapter gate's approved roots come from SOVRA_SERVING_APPROVED_ROOTS, absolute only",
        cli._approved_roots({"SOVRA_SERVING_APPROVED_ROOTS": "/a:/b"}) == (Path("/a"), Path("/b"))
        and cli._approved_roots({"SOVRA_SERVING_APPROVED_ROOTS": "/a:rel"}) == ()
        and cli._approved_roots({}) == (),
    )


# --- H ---------------------------------------------------------------------------------------------


class Clock:
    """The database clock's answer to `SELECT now()`."""

    def __init__(self, value: datetime) -> None:
        self.value = value
        self.rowcount = 1

    def scalar_one(self) -> datetime:
        return self.value


def part_h_interrupt() -> None:
    d = p1.deployment()
    b = p1.binding(d.id)
    at = datetime(2026, 12, 18, 1, 0, tzinfo=UTC)
    bound = timedelta(minutes=5)

    def run(answers: list[Any], older_than: Any = bound) -> tuple[Any, list[str], list[str]]:
        with doubles(answers) as (ran, audits):
            got = p1.code_of(
                ds.interrupt_staging,
                Session(),
                CTX,
                ACTOR,
                staging_id=uuid.uuid4(),
                older_than=older_than,
            )
        return (
            got,
            [render(st).replace(" = ", "=") for _o, st in ran],
            [a["action"] for a in audits],
        )

    got, sql, audits = run(
        [
            Result(staged(d, b, updated_at=at)),
            Clock(at + bound + timedelta(seconds=1)),
            Result(rowcount=1),
        ]
    )
    check(
        f"H: a staging unchanged for longer than the bound becomes failed stage_interrupted ({got})",
        got is None
        and sql[0].rstrip().endswith("FOR UPDATE")
        and "deployment_stagings" in sql[0]
        and f"organization_id='{ORG}'" in sql[0]
        and sql[1].startswith("SELECT clock_timestamp()")
        and "SET state='failed'" in sql[2]
        and "failure_code='stage_interrupted'" in sql[2]
        and "deployment_stagings.state='staging'" in sql[2]
        and audits == ["deployment_staging.failed"],
    )
    got, sql, audits = run(
        [
            Result(staged(d, b, state="created", updated_at=at)),
            Clock(at + timedelta(hours=2)),
            Result(rowcount=1),
            Result(rowcount=1),
        ]
    )
    check(
        "H: a created staging left behind goes through staging to failed (the guard's only edges)",
        got is None
        and "SET state='staging'" in sql[2]
        and "deployment_stagings.state='created'" in sql[2]
        and "SET state='failed'" in sql[3]
        and audits == ["deployment_staging.staging", "deployment_staging.failed"],
    )
    for label, now in (
        ("exactly the bound", at + bound),
        ("younger than the bound", at + timedelta(seconds=30)),
        ("a clock behind the row", at - timedelta(minutes=1)),
        ("a clock behind the row by more than the bound", at - timedelta(minutes=10)),
    ):
        got, sql, audits = run([Result(staged(d, b, updated_at=at)), Clock(now)])
        check(
            f"H: a staging unchanged for {label} is staging_in_progress, nothing written",
            got == "staging_in_progress" and len(sql) == 2 and audits == [],
        )
    for state in ("qualified", "failed", "blocked", "withdrawn", "Staging"):
        got, sql, audits = run([Result(staged(d, b, state=state, updated_at=at))])
        check(
            f"H: a {state!r} staging is state_changed, nothing else runs",
            got == "state_changed" and len(sql) == 1,
        )
    got, sql, _ = run([Result(None)])
    check(
        "H: an id this organization does not hold is not_found",
        got == "not_found" and len(sql) == 1,
    )
    for value in (timedelta(0), timedelta(seconds=-1), 300, None):
        got, sql, _ = run([], older_than=value)
        check(
            f"H: a bound that is not a positive duration ({value!r}) is invalid_request, nothing runs",
            got == "invalid_request" and sql == [],
        )


def main() -> None:
    part_a_stage()
    part_b_gateway_chat()
    part_b2_route()
    part_b3_probe()
    part_c_evidence()
    part_d_qualify()
    part_e_binding()
    part_f_cli()
    part_g_store()
    part_h_interrupt()
    if FAILURES:
        print(f"{CRITERION}: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print(f"{CRITERION}: all checks passed")


if __name__ == "__main__":
    main()
