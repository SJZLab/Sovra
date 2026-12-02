#!/usr/bin/env python3
"""FTF-0614-P3 real-gateway proof: one screened model turn through a real LiteLLM gateway.

Control-plane ruling (d): this proof needs a real gateway and its key, which CI does not have.
Without them it prints BLOCKED_EXTERNAL with the exact need and exits 2 -- it never exits 0
without having run, and it is not wired as a passing CI step (CI runs the loopback proof in
tests/tasks/test_ftf_0614_p3.py). With them it:

1. resolves the gateway host once with the FTF-H006 policy (https only, no private range) and
   pins the first validated address, before any guard is armed (ruling a);
2. arms the Inspect run's network guard admitting exactly that host, port and address;
3. sends one screened request through `BridgeHook.model_request` with the production
   transport (`chat_transport`, #1182's `gateway_fetch`), and requires a captured, filtered
   response with zero refused network attempts;
4. proves the guard still refuses a second connection outside the request.

Needs: SOVRA_LITELLM_GATEWAY_URL (https base URL), SOVRA_LITELLM_GATEWAY_KEY (the route's key),
SOVRA_LITELLM_MODEL_ROUTE (the alias).

Run: uv run python3 tests/integration/test_ftf_0614_p3_gateway.py
"""

from __future__ import annotations

import os
import socket
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

NEEDS = ("SOVRA_LITELLM_GATEWAY_URL", "SOVRA_LITELLM_GATEWAY_KEY", "SOVRA_LITELLM_MODEL_ROUTE")
EXIT_BLOCKED_EXTERNAL = 2


def main() -> int:
    missing = [name for name in NEEDS if not os.environ.get(name, "").strip()]
    if missing:
        print(
            "BLOCKED_EXTERNAL: FTF-0614-P3 real-gateway proof not run -- needs "
            + ", ".join(missing)
            + " (a real LiteLLM gateway https base URL, the route's key and its model alias)"
        )
        return EXIT_BLOCKED_EXTERNAL

    from packages.security.outbound_guard import resolve_and_validate
    from workers.evaluation import gateway_route as gr
    from workers.evaluation.adapters.inspect_adapter import runtime_bridge as rb
    from workers.evaluation.adapters.inspect_adapter.provider_boundary import ScreeningPolicy

    failures: list[str] = []
    parts = urlsplit(os.environ["SOVRA_LITELLM_GATEWAY_URL"].strip())
    if parts.scheme != "https" or not parts.hostname:
        print("BLOCKED_EXTERNAL: SOVRA_LITELLM_GATEWAY_URL must be an https URL")
        return EXIT_BLOCKED_EXTERNAL
    port = parts.port or 443
    try:
        addresses = resolve_and_validate(parts.hostname, port, gr.DEFAULT_ROUTE_POLICY)
    except Exception as exc:  # noqa: BLE001 -- a real failure, reported, never a pass
        print(
            "FAIL [FTF-0614-P3 REAL-GATEWAY] the gateway did not resolve under H006: "
            + type(exc).__name__,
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
    hook = rb.BridgeHook(
        policy=ScreeningPolicy("standard", "standard", None, frozenset()),
        approved_settings={},
        route=route.admitted(),
        transport=gr.chat_transport(route),
    )
    with rb._NetworkGuard(route.admitted()) as guard:
        try:
            outcome = hook.model_request(
                {"messages": [{"role": "user", "content": "Reply with the word ready."}]}
            )
        except (rb.BridgeError, gr.GatewayCallError) as exc:
            outcome = None
            failures.append(f"the screened model turn failed: {getattr(exc, 'code', exc)}")
        admitted_attempts = guard.attempts
        try:
            socket.create_connection((route.address, route.port), timeout=5).close()
        except rb.BridgeError:
            pass
        except OSError:
            pass
        refused_outside = guard.attempts - admitted_attempts
    if outcome is not None and not hasattr(outcome, "evidence"):
        failures.append("the response was not captured and filtered by the hook")
    if admitted_attempts != 0:
        failures.append(f"the admitted request recorded {admitted_attempts} refused attempts")
    if refused_outside < 1:
        failures.append("a connection outside the screened request was not refused")
    if failures:
        for failure in failures:
            print(f"FAIL [FTF-0614-P3 REAL-GATEWAY] {failure}", file=sys.stderr)
        return 1
    print("FTF-0614-P3 real-gateway proof: one screened turn through the real gateway, passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
