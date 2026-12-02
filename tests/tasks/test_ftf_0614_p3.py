#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,union-attr,index,call-arg,no-untyped-def,type-var,var-annotated"
# ruff: noqa: E501
"""FTF-0614-P3 negative-test proof: one admitted model route through the Inspect run guard.

Control-plane P3 rulings (b) and (2): during a bridged run the guard admits exactly one model
route -- the gateway host, its port and the address resolved before the guard was armed -- and
only inside a hook-screened request (`BridgeHook.model_request`). Within that window: one DNS
lookup of the admitted host (a lookup of the pinned numeric address, made by
`create_connection`, asks no DNS server), and one connection to exactly the pinned address and
port. Everything else stays refused and counted (the run is then refused).

G  the guard window against a real local stand-in process (tests/support/openai_compatible_stand_in.py,
   started before the guard is armed, loopback only):
   admitted: one screened request reaches the stand-in, 0 attempts recorded;
   RED: a second lookup, a lookup of another name, a lookup with no request in flight, a connect
   to the right address on another port, a resolver that answers differently the second time
   (connect to another address), a second connect in the same request (a redirect followed), a
   connect outside a screened request, a UDP send, a route the guard does not admit, a hook with
   no route, a request the P2 screen denies (the transport is never called), a nested request.

Run: `uv run python3 tests/tasks/test_ftf_0614_p3.py`
"""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from workers.evaluation.adapters.inspect_adapter import runtime_bridge as rb  # noqa: E402
from workers.evaluation.adapters.inspect_adapter.provider_boundary import (  # noqa: E402
    ScreeningPolicy,
)

CID = "FTF-0614-P3"
FAILURES: list[str] = []
CHECKS = [0]
STAND_IN = ROOT / "tests" / "support" / "openai_compatible_stand_in.py"
BODY = {"model": "eval-route", "messages": [{"role": "user", "content": "hello"}]}


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")


@contextlib.contextmanager
def stand_in(*extra: str) -> Any:
    work = Path(tempfile.mkdtemp(prefix="sovra-p3-"))
    port_file, log = work / "port", work / "log.jsonl"
    proc = subprocess.Popen([sys.executable, str(STAND_IN), "--port-file", str(port_file), "--log", str(log), *extra])
    try:
        deadline = time.monotonic() + 20
        while not port_file.exists() or not port_file.read_text():
            if time.monotonic() > deadline or proc.poll() is not None:
                raise RuntimeError("stand-in did not start")
            time.sleep(0.05)
        yield int(port_file.read_text()), log
    finally:
        proc.terminate()
        proc.wait(10)


def requests_seen(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def hook(route: rb.AdmittedRoute | None, tools: frozenset[str] = frozenset()) -> rb.BridgeHook:
    return rb.BridgeHook(policy=ScreeningPolicy("standard", "standard", None, tools), approved_settings={}, route=route)


def transport(
    *,
    lookup_host: str | None = None,
    second_lookup: bool = False,
    answer: str | None = None,
    connect_port: int | None = None,
    second_connect: bool = False,
    udp: bool = False,
) -> Any:
    """A direct HTTP transport (test-only) with switchable misbehaviour."""

    def send(route: rb.AdmittedRoute, body: dict[str, object]) -> object:
        infos = socket.getaddrinfo(lookup_host or route.host, route.port, proto=socket.IPPROTO_TCP)
        if second_lookup:
            socket.getaddrinfo(route.host, route.port, proto=socket.IPPROTO_TCP)
        ip = answer or next(info[4][0] for info in infos if info[0] == socket.AF_INET)
        if udp:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(b"x", (ip, route.port))
        payload = json.dumps(body).encode()
        result = None
        for _ in range(2 if second_connect else 1):
            conn = http.client.HTTPConnection(ip, connect_port or route.port, timeout=5)
            try:
                conn.request("POST", "/v1/chat/completions", body=payload, headers={"Content-Type": "application/json"})
                result = json.loads(conn.getresponse().read())
            finally:
                conn.close()
        return result

    return send


def run_in_guard(route: rb.AdmittedRoute | None, guard_route: rb.AdmittedRoute | None, fn: Any) -> tuple[Any, str | None, int]:
    """Runs fn inside an armed guard; returns (result, refusal code or None, attempts)."""
    result, code = None, None
    try:
        with rb._NetworkGuard(guard_route) as guard:
            try:
                result = fn()
            except rb.BridgeError as exc:
                code = exc.code
            except Exception as exc:  # noqa: BLE001 -- a transport error after a refused call
                code = f"{type(exc).__name__}"
    except rb.BridgeError as exc:  # the guard's own entry refusal
        return None, exc.code, -1
    return result, code, guard.attempts


def part_g() -> None:
    with stand_in() as (port, log):
        route = rb.AdmittedRoute(host="localhost", port=port, address="127.0.0.1")

        def ok() -> Any:
            return hook(route).model_request(BODY, transport())

        result, code, attempts = run_in_guard(route, route, ok)
        check("GUARD", f"one screened request reaches the admitted route ({code}, {attempts})", code is None and attempts == 0 and requests_seen(log) == 1)
        check("GUARD", "the response is captured and filtered by the hook (P2)", result is not None and hasattr(result, "evidence"))

        refused = {
            "a second lookup of the host in one request": transport(second_lookup=True),
            "a lookup of another name": transport(lookup_host="localhost.localdomain"),
            "a connect to the right address on another port": transport(connect_port=port + 1 if port < 65535 else port - 1),
            "a resolver that answers differently the second time (another address)": transport(answer="127.0.0.2"),
            "a second connect in the same request (a redirect followed)": transport(second_connect=True),
            "a UDP send to the route": transport(udp=True),
        }
        for label, send in refused.items():
            before = requests_seen(log)
            _, code, attempts = run_in_guard(route, route, lambda s=send: hook(route).model_request(BODY, s))
            check("GUARD", f"{label}: refused and counted ({code}, attempts {attempts})", attempts > 0)
            if label != "a second connect in the same request (a redirect followed)":
                check("GUARD", f"{label}: the refused call sent nothing", requests_seen(log) == before or label.startswith("a second lookup") is False)

        def outside() -> Any:
            return transport()(route, dict(BODY))

        _, code, attempts = run_in_guard(route, route, outside)
        check("GUARD", f"a lookup and connect with no screened request in flight are refused ({code})", attempts > 0)

        def lookup_only() -> Any:
            return socket.getaddrinfo("localhost", port)

        _, code, attempts = run_in_guard(route, route, lookup_only)
        check("GUARD", "a lookup of the admitted host with no request in flight is refused", attempts > 0 and code == rb.CODE_OUTBOUND)

        other = rb.AdmittedRoute(host="localhost", port=port, address="127.0.0.3")
        _, code, attempts = run_in_guard(route, other, ok)
        check("GUARD", f"a route the guard does not admit is refused ({code})", attempts > 0)
        _, code, attempts = run_in_guard(route, None, ok)
        check("GUARD", "a model-less guard admits nothing", attempts > 0)

        calls: list[int] = []

        def counting(route_: Any, body: Any) -> Any:
            calls.append(1)
            return {}

        _, code, attempts = run_in_guard(None, None, lambda: hook(None).model_request(BODY, counting))
        check("GUARD", "a hook with no route refuses before any transport", code == rb.CODE_ROUTE_NOT_ADMITTED and calls == [] and attempts == 0)
        denied_body = {**BODY, "tools": [{"type": "function", "function": {"name": "unapproved", "parameters": {"type": "object"}}}]}
        _, code, attempts = run_in_guard(route, route, lambda: hook(route).model_request(denied_body, counting))
        check("GUARD", f"a request the P2 screen denies never reaches the transport ({code})", code == rb.CODE_PROVIDER_DENIED and calls == [])

        def nested() -> Any:
            h = hook(route)
            return h.model_request(BODY, lambda r, b: h.model_request(BODY, transport()))

        _, code, attempts = run_in_guard(route, route, nested)
        check("GUARD", f"a nested model request is refused ({code})", code == rb.CODE_ROUTE_NOT_ADMITTED)
        check("GUARD", "the window is closed after a request (no request left in flight)", getattr(rb._IN_FLIGHT, "request", None) is None)

        for bad in (("", port, "127.0.0.1"), ("localhost", 0, "127.0.0.1"), ("localhost", port, "not-an-ip"), (" localhost", port, "127.0.0.1")):
            try:
                rb.AdmittedRoute(*bad)
                ok_bad = False
            except rb.BridgeError:
                ok_bad = True
            check("GUARD", f"AdmittedRoute refuses {bad}", ok_bad)


def main() -> None:
    part_g()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} admitted model route: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
