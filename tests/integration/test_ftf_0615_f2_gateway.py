#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0615 F2 real-gateway proof: the runaway bounds over REAL model turns through the
organization's LiteLLM gateway.

Like the FTF-0614-P3 real-gateway proof (Control-plane ruling (d)), this needs a real gateway
and its key, which CI does not have. Without them it prints BLOCKED_EXTERNAL with the exact need
and exits 2 -- it never exits 0 without having run, and it is not a passing CI step.

The owed row FTF-0615 in docs/certifications/gpu-owed.md names this script, run with the three
variables below, as the command that proves its clause on the real gateway. What each part of
that row rests on:
- "an assistant loop and the model-turn bound over real model turns through the gateway are
  stopped": this script, cases a and b below;
- "... and stored as model_fail with loop_detected and max_steps_exceeded": this script records
  each run through the real recorder into the FTF-0614-P2 harness's sink and checks the stored
  status and termination there; the same verdicts written into PostgreSQL are the S5 and F2
  real-store proofs' (a scripted transport behind the real hook), not this script's;
- the row's "BLOCKED, exit 3, nothing recorded" is what the worker does with no gateway route or
  key configured; this script's own refusal to run without its variables is BLOCKED_EXTERNAL,
  exit 2.

With them, the route is resolved once under the FTF-H006 policy (https only, no private range,
the first validated address pinned) and every model turn goes through `run_development_suite`'s
real hook and the production transport (`chat_transport`) to that gateway, under the run's
network guard. The runner's own sink and object store are the FTF-0614-P2 harness's (the stored
path of the same verdicts is the S5 and F2 PostgreSQL proofs'):

  a. ASSISTANT LOOP: case c-01 asks the same deterministic question, at temperature 0 with a
     fixed seed, until a turn is refused (at most eight). The turn refused is the one whose answer is the third identical one (judged
     from the content-free identities of the answered turns, whatever the model said): the case
     ends `loop_detected`, model_fail, and its stored termination counts the model turns it was
     charged; the run records, and nothing failed at the gateway.
  b. MODEL-TURN BOUND: with max_steps 2, case c-01 asks for four turns: turns 3 and 4 are refused
     before they are sent (`max_steps_exceeded`), exactly 2 + 1 + 1 requests reach the gateway,
     and the case ends `max_steps_exceeded`, model_fail, 2 `model_turn` steps.

Needs: SOVRA_LITELLM_GATEWAY_URL (https base URL), SOVRA_LITELLM_GATEWAY_KEY (the route's key),
SOVRA_LITELLM_MODEL_ROUTE (the alias).

Run: uv run python3 tests/integration/test_ftf_0615_f2_gateway.py
"""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

NEEDS = ("SOVRA_LITELLM_GATEWAY_URL", "SOVRA_LITELLM_GATEWAY_KEY", "SOVRA_LITELLM_MODEL_ROUTE")
EXIT_BLOCKED_EXTERNAL = 2
CID = "FTF-0615-F2 REAL-GATEWAY"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prove(route: Any, transport: Any = None) -> tuple[list[str], int]:
    """Runs the two cases over `route`. `transport` None is the production transport (the
    real gateway); the task proof passes a scripted one to show these checks can fail."""
    from workers.evaluation import job_runner as jr

    t15 = _load("ftf_0615_task_for_gateway", ROOT / "tests" / "tasks" / "test_ftf_0615.py")
    s3 = _load("ftf_0615_s3_task_for_gateway", ROOT / "tests" / "tasks" / "test_ftf_0615_s3.py")
    p2 = t15.p2
    adapters = _load(
        "sovra_test_support_runaway_adapters", ROOT / "tests" / "support" / "runaway_adapters.py"
    )
    failures: list[str] = []
    checks = [0]

    def check(description: str, condition: bool) -> None:
        checks[0] += 1
        if not condition:
            failures.append(f"FAIL [{CID}] {description}")

    def run(cls: type, max_steps: int) -> tuple[Any, Any, Any]:
        adapter = adapters.build(cls)
        saved = (jr._resolve_route, jr.chat_transport)
        jr._resolve_route = lambda *a, **k: route
        if transport is not None:
            jr.chat_transport = lambda _route, **_kw: transport
        try:
            h = p2.Harness()
            result = h.run(
                p2.request(
                    expected_source_fingerprint=adapter.attest().source_fingerprint,
                    limits=p2.limits(max_steps=max_steps),
                    model_route=route.alias,
                    gateway_connection_id=route.connection_id,
                ),
                adapter=adapter,
            )
        finally:
            jr._resolve_route, jr.chat_transport = saved
        return result, h, adapter

    def requests(h: Any) -> dict[str, str]:
        stored = dict(h.sink[-1][0].compatibility_tuple) if h.sink else {}
        return {k: v for k, v in stored.items() if k.startswith("model_requests_")}

    # ---- a. an assistant loop over real answers ------------------------------------------------
    result, h, adapter = run(adapters.AsksTheSame, max_steps=10)
    refusals, identities = adapter.refusals, adapter.identities
    turn = len(refusals)
    seen = Counter(i for i in identities if i is not None)
    check(
        f"a. a turn is refused as the loop ({refusals})",
        bool(refusals) and refusals[-1] == "loop_detected" and refusals[:-1] == [None] * (turn - 1),
    )
    check(
        f"a. ... exactly at the third identical answer: before it no answer came three times, and one came twice ({sorted(seen.values())}, turn {turn})",
        turn >= 3 and bool(seen) and max(seen.values()) == 2,
    )
    terms = s3._terminations(h) if h.sink else {}
    check(
        f"a. the run records; c-01 ends loop_detected, model_fail, charged {turn} model turns ({result.status}/{result.code}, {h.categories().get('c-01')}, {terms.get('c-01')})",
        result.status == "recorded"
        and dict(result.case_outcomes).get("c-01") == "loop_detected"
        and h.categories().get("c-01") == "model_fail"
        and terms.get("c-01") is not None
        and (terms["c-01"].reason, terms["c-01"].steps_used, terms["c-01"].step_unit)
        == ("loop_detected", turn, "model_turn"),
    )
    check(
        f"a. no request failed at the gateway ({result.model_request_failures}, {requests(h)})",
        result.model_request_failures == ()
        and requests(h).get("model_requests_failed") == "0"
        and requests(h).get("model_requests_refused") == "0",
    )

    # ---- b. the model-turn bound over real turns ------------------------------------------------
    result, h, adapter = run(adapters.AsksForTurns, max_steps=2)
    terms = s3._terminations(h) if h.sink else {}
    check(
        f"b. turns 3 and 4 are refused before they are sent ({adapter.refusals})",
        adapter.refusals == [None, None, "max_steps_exceeded", "max_steps_exceeded"],
    )
    check(
        f"b. exactly 2 + 1 + 1 requests reached the gateway, none failed ({requests(h)})",
        requests(h)
        == {
            "model_requests_succeeded": "4",
            "model_requests_failed": "0",
            "model_requests_refused": "0",
        },
    )
    check(
        f"b. the run records; c-01 ends max_steps_exceeded, model_fail, 2 model turns ({result.status}, {terms.get('c-01')})",
        result.status == "recorded"
        and h.categories().get("c-01") == "model_fail"
        and terms.get("c-01") is not None
        and (terms["c-01"].reason, terms["c-01"].steps_used, terms["c-01"].step_unit)
        == ("max_steps_exceeded", 2, "model_turn"),
    )
    return failures, checks[0]


def main() -> int:
    missing = [name for name in NEEDS if not os.environ.get(name, "").strip()]
    if missing:
        print(
            "BLOCKED_EXTERNAL: FTF-0615-F2 real-gateway proof not run -- needs "
            + ", ".join(missing)
            + " (a real LiteLLM gateway https base URL, the route's key and its model alias)"
        )
        return EXIT_BLOCKED_EXTERNAL

    from packages.security.outbound_guard import resolve_and_validate
    from workers.evaluation import gateway_route as gr

    parts = urlsplit(os.environ["SOVRA_LITELLM_GATEWAY_URL"].strip())
    if parts.scheme != "https" or not parts.hostname:
        print("BLOCKED_EXTERNAL: SOVRA_LITELLM_GATEWAY_URL must be an https URL")
        return EXIT_BLOCKED_EXTERNAL
    port = parts.port or 443
    try:
        addresses = resolve_and_validate(parts.hostname, port, gr.DEFAULT_ROUTE_POLICY)
    except Exception as exc:  # noqa: BLE001 -- a real failure, reported, never a pass
        print(
            f"FAIL [{CID}] the gateway did not resolve under H006: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    route = gr.GatewayRoute(
        alias=os.environ["SOVRA_LITELLM_MODEL_ROUTE"].strip(),
        scheme="https",
        host=parts.hostname,
        port=port,
        address=addresses[0][1],
        base_path=parts.path.rstrip("/"),
        connection_id=uuid.uuid4(),
        credential=os.environ["SOVRA_LITELLM_GATEWAY_KEY"].strip(),
    )
    failures, checks = prove(route)
    if failures:
        for failure in failures:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(failures)} failure(s) of {checks} checks", file=sys.stderr)
        return 1
    print(f"{CID} proof: all {checks} checks passed over real model turns")
    return 0


if __name__ == "__main__":
    sys.exit(main())
