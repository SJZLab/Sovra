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
import dataclasses
import http.client
import importlib.util
import io
import ipaddress
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.outbound_guard import OutboundGuardError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402
from workers.evaluation import gateway_route as gr  # noqa: E402

from app.operations import effect_gate as _effect_gate  # noqa: E402

# FTF-1603-P1: this proof drives the command with doubles and a dummy database url; no restore hold
# table exists behind them (the hold gate has its own proof, tests/tasks/test_ftf_1603_p1.py).
_effect_gate.GATE_READER = lambda environ, organization_id: None
from workers.evaluation import job_runner as jr  # noqa: E402
from workers.evaluation.adapters.inspect_adapter import runtime_bridge as rb  # noqa: E402
from workers.evaluation.adapters.inspect_adapter.provider_boundary import (  # noqa: E402
    ScreeningPolicy,
)

from app.db.tenant_context import TenantContext  # noqa: E402
from app.litellm.connection_crud import ConnectionNotFoundError  # noqa: E402

CID = "FTF-0614-P3"
ORG = uuid.UUID("aaaaaaaa-0000-4000-8000-00000000a001")  # the P2 harness organization
CONN = uuid.UUID("00000000-0000-4000-8000-0000000000c1")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000c2")
FAILURES: list[str] = []
CHECKS = [0]
STAND_IN = ROOT / "tests" / "support" / "openai_compatible_stand_in.py"
BODY = {"model": "eval-route", "messages": [{"role": "user", "content": "hello"}]}


def check(area: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID} {area}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # scripts/mutation_gate.py sets this only while a mutant is under test, never for the
            # baseline: the first failed check already kills the mutant, so stop here. The failure
            # is recorded first, so a caller that swallowed this exit could not make it a pass.
            print(FAILURES[-1])
            sys.exit(1)


@contextlib.contextmanager
def stand_in(*extra: str) -> Any:
    work = Path(tempfile.mkdtemp(prefix="sovra-p3-"))
    port_file, log = work / "port", work / "log.jsonl"
    proc = subprocess.Popen(
        [sys.executable, str(STAND_IN), "--port-file", str(port_file), "--log", str(log), *extra]
    )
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


def hook(
    route: rb.AdmittedRoute | None, transport_: Any = None, tools: frozenset[str] = frozenset()
) -> rb.BridgeHook:
    return rb.BridgeHook(
        policy=ScreeningPolicy("standard", "standard", None, tools),
        approved_settings={},
        route=route,
        transport=transport_,
    )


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
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                result = json.loads(conn.getresponse().read())
            finally:
                conn.close()
        return result

    return send


def run_in_guard(
    route: rb.AdmittedRoute | None, guard_route: rb.AdmittedRoute | None, fn: Any
) -> tuple[Any, str | None, int]:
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
            return hook(route, transport()).model_request(BODY)

        result, code, attempts = run_in_guard(route, route, ok)
        check(
            "GUARD",
            f"one screened request reaches the admitted route ({code}, {attempts})",
            code is None and attempts == 0 and requests_seen(log) == 1,
        )
        check(
            "GUARD",
            "the response is captured and filtered by the hook (P2)",
            result is not None and hasattr(result, "evidence"),
        )

        refused = {
            "a second lookup of the host in one request": transport(second_lookup=True),
            "a lookup of another name": transport(lookup_host="localhost.localdomain"),
            "a connect to the right address on another port": transport(
                connect_port=port + 1 if port < 65535 else port - 1
            ),
            "a resolver that answers differently the second time (another address)": transport(
                answer="127.0.0.2"
            ),
            "a second connect in the same request (a redirect followed)": transport(
                second_connect=True
            ),
            "a UDP send to the route": transport(udp=True),
        }
        for label, send in refused.items():
            before = requests_seen(log)
            _, code, attempts = run_in_guard(
                route, route, lambda s=send: hook(route, s).model_request(BODY)
            )
            check(
                "GUARD", f"{label}: refused and counted ({code}, attempts {attempts})", attempts > 0
            )
            if label != "a second connect in the same request (a redirect followed)":
                check(
                    "GUARD", f"{label}: the refused call sent nothing", requests_seen(log) == before
                )
            else:
                check(
                    "GUARD",
                    f"{label}: only the first connection's request was sent",
                    requests_seen(log) == before + 1,
                )

        def outside() -> Any:
            return transport()(route, dict(BODY))

        _, code, attempts = run_in_guard(route, route, outside)
        check(
            "GUARD",
            f"a lookup and connect with no screened request in flight are refused ({code})",
            attempts > 0,
        )

        def lookup_only() -> Any:
            return socket.getaddrinfo("localhost", port)

        _, code, attempts = run_in_guard(route, route, lookup_only)
        check(
            "GUARD",
            "a lookup of the admitted host with no request in flight is refused",
            attempts > 0 and code == rb.CODE_OUTBOUND,
        )

        other = rb.AdmittedRoute(host="localhost", port=port, address="127.0.0.3")
        _, code, attempts = run_in_guard(route, other, ok)
        check("GUARD", f"a route the guard does not admit is refused ({code})", attempts > 0)
        _, code, attempts = run_in_guard(route, None, ok)
        check("GUARD", "a model-less guard admits nothing", attempts > 0)

        calls: list[int] = []

        def counting(route_: Any, body: Any) -> Any:
            calls.append(1)
            return {}

        _, code, attempts = run_in_guard(
            None, None, lambda: hook(None, counting).model_request(BODY)
        )
        check(
            "GUARD",
            "a hook with no route refuses before any transport",
            code == rb.CODE_ROUTE_NOT_ADMITTED and calls == [] and attempts == 0,
        )
        _, code, attempts = run_in_guard(
            route, route, lambda: hook(route, None).model_request(BODY)
        )
        check(
            "GUARD",
            "a hook with a route but no transport refuses (an adapter never brings its own)",
            code == rb.CODE_ROUTE_NOT_ADMITTED and attempts == 0,
        )
        denied_body = {
            **BODY,
            "tools": [
                {
                    "type": "function",
                    "function": {"name": "unapproved", "parameters": {"type": "object"}},
                }
            ],
        }
        _, code, attempts = run_in_guard(
            route, route, lambda: hook(route, counting).model_request(denied_body)
        )
        check(
            "GUARD",
            f"a request the P2 screen denies never reaches the transport ({code})",
            code == rb.CODE_PROVIDER_DENIED and calls == [],
        )

        def nested() -> Any:
            holder: dict[str, Any] = {}
            h = hook(route, lambda r, b: holder["h"].model_request(BODY))
            holder["h"] = h
            return h.model_request(BODY)

        _, code, attempts = run_in_guard(route, route, nested)
        check(
            "GUARD",
            f"a nested model request is refused ({code})",
            code == rb.CODE_ROUTE_NOT_ADMITTED,
        )
        check(
            "GUARD",
            "the window is closed after a request (no request left in flight)",
            getattr(rb._IN_FLIGHT, "request", None) is None,
        )

        for bad in (
            ("", port, "127.0.0.1"),
            ("localhost", 0, "127.0.0.1"),
            ("localhost", port, "not-an-ip"),
            (" localhost", port, "127.0.0.1"),
        ):
            try:
                rb.AdmittedRoute(*bad)
                ok_bad = False
            except rb.BridgeError:
                ok_bad = True
            check("GUARD", f"AdmittedRoute refuses {bad}", ok_bad)

        for bad in (
            ("localhost ", port, "127.0.0.1"),
            ("localhost", 65536, "127.0.0.1"),
            ("localhost", port, b"127.0.0.1"),
            ("localhost", port, 2130706433),
        ):
            try:
                rb.AdmittedRoute(*bad)
                ok_bad = False
            except rb.BridgeError:
                ok_bad = True
            check("GUARD", f"AdmittedRoute refuses {bad!r}", ok_bad)
        check(
            "GUARD",
            "AdmittedRoute accepts ports 1 and 65535 (the bounds are exact)",
            rb.AdmittedRoute("h", 1, "10.0.0.1").port == 1
            and rb.AdmittedRoute("h", 65535, "::1").ip.version == 6,
        )

        upper = rb.AdmittedRoute("LOCALHOST", port, "127.0.0.1")
        _, code, attempts = run_in_guard(
            upper,
            upper,
            lambda: hook(upper, lambda r, b: socket.getaddrinfo("localhost", r.port)).model_request(
                BODY
            ),
        )
        check(
            "GUARD",
            f"the admitted host matches exactly: a lookup differing only in case is refused ({code}, {attempts})",
            attempts > 0,
        )
        in_flight = rb._InFlight(route)
        check(
            "GUARD",
            "a connect address that is not an (ip, port) tuple is never admitted",
            rb._admit_connect(in_flight, [route.address, route.port]) is False
            and rb._admit_connect(in_flight, (route.address,)) is False
            and in_flight.connects == 0
            and rb._admit_connect(in_flight, (route.address, route.port)) is True,
        )

        called: list[int] = []
        _, code, attempts = run_in_guard(
            route,
            route,
            lambda: hook(route, lambda r, b: called.append(1)).model_request(
                ["not", "a", "mapping"]
            ),
        )
        check(
            "GUARD",
            f"a request body that is not a mapping is refused before the transport ({code})",
            code == rb.CODE_INVALID_REQUEST and called == [],
        )

        for label, lookup in (
            (
                "a lookup of the admitted host on another port (no connect)",
                lambda r: socket.getaddrinfo(r.host, r.port + 1),
            ),
            (
                "a lookup of the admitted host in another letter case",
                lambda r: socket.getaddrinfo(r.host.upper(), r.port),
            ),
            (
                "a lookup of the pinned address on another port",
                lambda r: socket.getaddrinfo(r.address, r.port + 1),
            ),
        ):
            _, code, attempts = run_in_guard(
                route,
                route,
                lambda lookup=lookup: hook(route, lambda r, b: lookup(r)).model_request(BODY),
            )
            check("GUARD", f"{label} is refused ({code}, {attempts})", attempts > 0)
        _, code, attempts = run_in_guard(
            route,
            route,
            lambda: hook(
                route,
                lambda r, b: (
                    socket.getaddrinfo(r.address, r.port),
                    socket.getaddrinfo(r.address, r.port),
                    {},
                )[2],
            ).model_request(BODY),
        )
        check(
            "GUARD",
            f"lookups of the pinned numeric address on the admitted port are admitted (no DNS is asked) ({code}, {attempts})",
            attempts == 0,
        )

        part_g_direct(route, port, log)


def _listener(host: str, port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((host, port))
    listener.listen(4)
    listener.settimeout(0.3)
    return listener


def _reached(listener: socket.socket) -> bool:
    try:
        conn, _ = listener.accept()
    except (TimeoutError, OSError):
        return False
    conn.close()
    return True


def part_g_names() -> None:
    """Event names are matched exactly (Control-plane ruling on the P3 survivors): a case- or
    whitespace-variant of an audited name is not that event, so it is neither admitted nor
    refused as one -- it falls through to the audit hook's final `return`."""
    inet = SimpleNamespace(family=socket.AF_INET)
    calls: dict[str, tuple[object, ...]] = {
        "socket.__new__": (None, socket.AF_INET, socket.SOCK_DGRAM, 0),
        "socket.connect": (inet, ("203.0.113.9", 443)),
        "socket.sendto": (inet, b"x", ("203.0.113.9", 443)),
        "socket.sendmsg": (inet, ("203.0.113.9", 443)),
        "socket.getaddrinfo": ("gateway.example", 443, 0, 0, 0, 0),
        "socket.gethostbyname": ("gateway.example",),
        "socket.gethostbyaddr": ("203.0.113.9",),
        "socket.getnameinfo": (("203.0.113.9", 443), 0),
    }
    for name, args in calls.items():
        with rb._NetworkGuard(None) as guard:
            try:
                rb._audit(name, args)
                exact = "admitted"
            except rb.BridgeError:
                exact = "refused"
            outcomes = []
            for variant in (name.upper(), f" {name} ", name.title()):
                try:
                    rb._audit(variant, args)
                    outcomes.append("ignored")
                except rb.BridgeError:
                    outcomes.append("refused")
            attempts = guard.attempts
        check(
            "GUARD",
            f"{name}: refused outside a request, its case/whitespace variants are not it ({exact}, {outcomes})",
            exact == "refused" and outcomes == ["ignored"] * 3 and attempts == 1,
        )


def part_g_direct(route: rb.AdmittedRoute, port: int, log: Path) -> None:
    """Connects that make NO lookup first (review r1 F05/F06): only the connect check can stop
    them. Each target has a real listener, so a connect the guard let through is seen."""
    other_port = free_port()
    wrong_port = _listener("127.0.0.1", other_port)
    wrong_ip = _listener("127.0.0.2", port)  # the admitted port on another loopback address
    try:
        for label, target, listener in (
            (
                "a direct connect to the admitted address on another port",
                ("127.0.0.1", other_port),
                wrong_port,
            ),
            (
                "a direct connect to another address on the admitted port",
                ("127.0.0.2", port),
                wrong_ip,
            ),
            (
                "a resolver stub that answers another address, then a connect with no lookup",
                ("127.0.0.2", port),
                wrong_ip,
            ),
        ):

            def send(r: Any, b: Any, target: tuple[str, int] = target) -> Any:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(2)
                    sock.connect(target)
                return {}

            _, code, attempts = run_in_guard(
                route, route, lambda send=send: hook(route, send).model_request(BODY)
            )
            check(
                "GUARD",
                f"{label}: refused by the guard ({code}, attempts {attempts}), nothing reached",
                attempts > 0 and not _reached(listener),
            )

        def raw_right(r: Any, b: Any) -> Any:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(2)
                sock.connect((r.address, r.port))
            return {}

        _, code, attempts = run_in_guard(
            route, route, lambda: hook(route, raw_right).model_request(BODY)
        )
        check(
            "GUARD",
            f"a direct connect to exactly the admitted address and port is admitted ({code}, {attempts})",
            attempts == 0,
        )

        for label, family, kind, proto in (
            ("a UDP socket", socket.AF_INET, socket.SOCK_DGRAM, 0),
            ("a raw-type socket request", socket.AF_INET, socket.SOCK_RAW, 0),
            (
                "a stream socket of a non-TCP protocol (SCTP)",
                socket.AF_INET,
                socket.SOCK_STREAM,
                132,
            ),
            ("a stream socket of a non-INET family (netlink)", 16, socket.SOCK_STREAM, 0),
        ):

            def make(
                r: Any, b: Any, family: int = family, kind: int = kind, proto: int = proto
            ) -> Any:
                socket.socket(family, kind, proto).close()
                return {}

            _, code, attempts = run_in_guard(
                route, route, lambda make=make: hook(route, make).model_request(BODY)
            )
            check(
                "GUARD",
                f"{label} cannot even be created inside the window ({code}, {attempts})",
                attempts > 0,
            )

        import threading

        side: dict[str, Any] = {}

        def concurrent(r: Any, b: Any) -> Any:
            def other() -> None:
                side["lookup"] = _try(lambda: socket.getaddrinfo(r.host, r.port))
                side["connect"] = _try(
                    lambda: socket.create_connection((r.address, r.port), timeout=2).close()
                )

            t = threading.Thread(target=other)
            t.start()
            t.join(5)
            return transport()(r, b)

        _, code, attempts = run_in_guard(
            route, route, lambda: hook(route, concurrent).model_request(BODY)
        )
        check(
            "GUARD",
            f"another thread's lookup and connect during a request are refused; the request itself goes through ({side}, {code}, {attempts})",
            side.get("lookup") == "refused"
            and side.get("connect") == "refused"
            and attempts == 2
            and code is None,
        )
    finally:
        wrong_port.close()
        wrong_ip.close()


def _try(fn: Any) -> str:
    try:
        fn()
    except rb.BridgeError:
        return "refused"
    except OSError:
        return "os-error"
    return "ran"


# ------------------------------------------------------------------ R: route resolution (ruling a)


def loopback_policy(port: int) -> Any:
    return ConnectionPolicy(
        name="p3-loopback",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({port}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    )


@contextlib.contextmanager
def connections(**by_id: Any) -> Any:
    saved = gr.get_connection

    def fake(session: Any, context: Any, connection_id: Any) -> Any:
        found = by_id.get(str(connection_id))
        if found is None or found.organization_id != context.organization_id:
            raise ConnectionNotFoundError(str(connection_id))
        return found

    gr.get_connection = fake
    try:
        yield
    finally:
        gr.get_connection = saved


def connection(base_url: str, *, status: str = "active", org: uuid.UUID | None = None) -> Any:
    return SimpleNamespace(
        id=CONN,
        organization_id=org or ORG,
        status=status,
        base_url=base_url,
        secret_ref="openbao://secret/litellm/p3/key",
    )


def part_r() -> None:
    credential = f"cred-{uuid.uuid4().hex}"
    context = TenantContext(ORG)

    def resolve(
        base_url: str,
        *,
        alias: str = "eval-route",
        cred: Any = credential,
        policy: Any = None,
        resolver: Any = None,
        conn: Any = None,
        context_: Any = None,
    ) -> Any:
        kwargs: dict[str, Any] = {"policy": policy} if policy is not None else {}
        if resolver is not None:
            kwargs["resolver"] = resolver
        with connections(**{str(CONN): conn or connection(base_url)}):
            try:
                return gr.resolve_gateway_route(
                    SimpleNamespace(),
                    context_ or context,
                    connection_id=CONN,
                    alias=alias,
                    credential_resolver=lambda ref: cred,
                    **kwargs,
                )
            except gr.GatewayRouteBlocked as exc:
                return exc.code

    pinned = lambda host, port, policy: [(socket.AF_INET, "203.0.113.7")]  # noqa: E731
    route = resolve("https://gateway.example:8443/litellm/", resolver=pinned)
    check(
        "ROUTE",
        f"an active https connection resolves to one host, port and pinned address ({route!r})",
        isinstance(route, gr.GatewayRoute)
        and (route.scheme, route.host, route.port, route.address, route.base_path)
        == ("https", "gateway.example", 8443, "203.0.113.7", "/litellm"),
    )
    check(
        "ROUTE",
        "the route's chat URL keeps the host (TLS name) and the base path",
        isinstance(route, gr.GatewayRoute)
        and route.chat_url == "https://gateway.example:8443/litellm/v1/chat/completions",
    )
    check(
        "ROUTE",
        "the guard admits exactly this host, port and address",
        isinstance(route, gr.GatewayRoute)
        and route.admitted() == rb.AdmittedRoute("gateway.example", 8443, "203.0.113.7"),
    )
    check(
        "ROUTE",
        "the credential never appears in a repr",
        isinstance(route, gr.GatewayRoute)
        and credential not in repr(route)
        and credential not in str(route),
    )
    check(
        "ROUTE",
        "default port 443 for https",
        getattr(resolve("https://gateway.example", resolver=pinned), "port", None) == 443,
    )
    check(
        "ROUTE",
        "default port 80 for http where a policy allows http",
        getattr(
            resolve("http://gateway.example", resolver=pinned, policy=loopback_policy(80)),
            "port",
            None,
        )
        == 80,
    )
    other_scheme = dataclasses.replace(gr.DEFAULT_ROUTE_POLICY, allowed_schemes=frozenset({"gw"}))
    check(
        "ROUTE",
        "a scheme the policy allows but with no default port and no explicit port -> invalid",
        resolve("gw://gateway.example", resolver=pinned, policy=other_scheme)
        == gr.CODE_GATEWAY_ROUTE_INVALID,
    )
    for cred, label in (
        (None, "no secret"),
        ("", "an empty secret"),
        ("   ", "a blank secret"),
        (7, "a non-string secret"),
    ):
        check(
            "ROUTE",
            f"{label} -> gateway_key_not_configured",
            resolve("https://gateway.example", cred=cred, resolver=pinned)
            == gr.CODE_GATEWAY_KEY_NOT_CONFIGURED,
        )
    for base, label in (
        ("http://gateway.example", "plain http under the default policy"),
        ("https://user:pw@gateway.example", "userinfo in the base URL"),
        ("https://gateway.example/?x=1", "a query"),
        ("https://gateway.example/#f", "a fragment"),
        ("https://gateway.example:99999", "an invalid port"),
        ("HTTPS://gateway.example:443", "an upper-case scheme"),
        ("Https://gateway.example:443", "a mixed-case scheme"),
        (" https://gateway.example:443", "a scheme with leading whitespace"),
        ("https ://gateway.example:443", "a scheme with trailing whitespace"),
    ):
        check(
            "ROUTE",
            f"{label} -> gateway_route_invalid",
            resolve(base, resolver=pinned) == gr.CODE_GATEWAY_ROUTE_INVALID,
        )
    for alias in ("", " eval", "eval route", "eval\nroute", "-eval", "a" * 129, None):
        check(
            "ROUTE",
            f"alias {alias!r} -> gateway_route_invalid",
            resolve("https://gateway.example", alias=alias, resolver=pinned)
            == gr.CODE_GATEWAY_ROUTE_INVALID,
        )
    check(
        "ROUTE",
        "an inactive connection is not found",
        resolve(
            "https://gateway.example",
            conn=connection("https://gateway.example", status="disabled"),
            resolver=pinned,
        )
        == gr.CODE_GATEWAY_NOT_FOUND,
    )
    for near_active in ("Active", " active", "ACTIVE"):
        check(
            "ROUTE",
            f"a connection whose status is only near 'active' ({near_active!r}) is not found",
            resolve(
                "https://gateway.example",
                conn=connection("https://gateway.example", status=near_active),
                resolver=pinned,
            )
            == gr.CODE_GATEWAY_NOT_FOUND,
        )
    check(
        "ROUTE",
        "another organization's connection is not found",
        resolve(
            "https://gateway.example",
            conn=connection("https://gateway.example", org=uuid.uuid4()),
            resolver=pinned,
        )
        == gr.CODE_GATEWAY_NOT_FOUND,
    )

    def refusing(host: str, port: int, policy: Any) -> Any:
        raise OutboundPolicyError("private")

    def failing(host: str, port: int, policy: Any) -> Any:
        raise OutboundGuardError("dns")

    check(
        "ROUTE",
        "an address the H006 policy refuses -> gateway_unresolved",
        resolve("https://gateway.example", resolver=refusing) == gr.CODE_GATEWAY_UNRESOLVED,
    )
    check(
        "ROUTE",
        "a failed lookup -> gateway_unresolved",
        resolve("https://gateway.example", resolver=failing) == gr.CODE_GATEWAY_UNRESOLVED,
    )
    check(
        "ROUTE",
        "no address -> gateway_unresolved",
        resolve("https://gateway.example", resolver=lambda h, p, q: [])
        == gr.CODE_GATEWAY_UNRESOLVED,
    )
    order: list[str] = []

    def tracking(host: str, port: int, policy: Any) -> Any:
        order.append("dns")
        return [(socket.AF_INET, "203.0.113.7")]

    def key_reader(ref: str) -> None:
        order.append("key")

    with connections(**{str(CONN): connection("https://gateway.example")}):
        try:
            gr.resolve_gateway_route(
                SimpleNamespace(),
                context,
                connection_id=CONN,
                alias="eval-route",
                credential_resolver=key_reader,
                resolver=tracking,
            )
        except gr.GatewayRouteBlocked:
            pass
    check("ROUTE", "the secret is read only after the route resolved", order == ["dns", "key"])
    check(
        "ROUTE",
        "the real H006 resolver refuses loopback under the default policy",
        resolve("https://127.0.0.1") == gr.CODE_GATEWAY_UNRESOLVED,
    )
    seen_refs: list[str] = []
    env_resolver = gr.openbao_credential_resolver({})
    check(
        "ROUTE",
        "with no secret manager configured the OpenBao resolver yields nothing",
        env_resolver("openbao://secret/litellm/p3/key") is None,
    )
    secret = f"bao-{uuid.uuid4().hex}"
    real_from_env, real_resolve = gr.OpenBaoConfig.from_env, gr.resolve_secret_ref

    def fake_resolve(ref: str, *, config: Any) -> str:
        seen_refs.append(ref)
        return secret

    gr.OpenBaoConfig.from_env = staticmethod(lambda env: SimpleNamespace())  # type: ignore[method-assign]
    gr.resolve_secret_ref = fake_resolve  # type: ignore[assignment]
    try:
        resolved = gr.openbao_credential_resolver({})("openbao://secret/litellm/p3/key")
    finally:
        gr.OpenBaoConfig.from_env = real_from_env  # type: ignore[method-assign]
        gr.resolve_secret_ref = real_resolve
    check(
        "ROUTE",
        "with a secret manager the OpenBao resolver returns the secret for exactly that reference",
        resolved == secret and seen_refs == ["openbao://secret/litellm/p3/key"],
    )


# --------------------------------------------------------------- T: the chat transport (#1182)


def part_t() -> None:
    credential = f"cred-{uuid.uuid4().hex}"
    with stand_in() as (port, log):
        policy = loopback_policy(port)
        route = gr.GatewayRoute(
            "eval-route", "http", "127.0.0.1", port, "127.0.0.1", "", CONN, credential, policy
        )
        send = gr.chat_transport(route, timeout=5)
        result = send(
            route.admitted(),
            {"model": "something-else", "messages": [{"role": "user", "content": "hi"}]},
        )
        seen = [json.loads(line) for line in log.read_text().splitlines()]
        check(
            "TRANSPORT",
            "one POST to <base>/v1/chat/completions",
            len(seen) == 1 and seen[0]["path"] == "/v1/chat/completions",
        )
        check(
            "TRANSPORT",
            "the route's credential as a bearer token",
            seen[0]["authorization"] == f"Bearer {credential}",
        )
        check(
            "TRANSPORT",
            "the model is the route's alias, whatever the adapter asked",
            json.loads(seen[0]["body"])["model"] == "eval-route",
        )
        check(
            "TRANSPORT",
            "the parsed JSON body is returned for the hook's P2 capture",
            isinstance(result, dict)
            and result["choices"][0]["message"]["content"] == "stand-in answer",
        )
        other = rb.AdmittedRoute("127.0.0.1", port, "127.0.0.2")
        check(
            "TRANSPORT",
            "a different admitted route is refused before any request",
            call_code(lambda: send(other, {})) == "gateway_route_mismatch"
            and requests_seen(log) == 1,
        )
        refusing_policy = ConnectionPolicy(
            name="p3-deny", allowed_schemes=frozenset({"http"}), allowed_ports=frozenset({port})
        )
        denied = gr.chat_transport(
            gr.GatewayRoute(
                "eval-route",
                "http",
                "127.0.0.1",
                port,
                "127.0.0.1",
                "",
                CONN,
                credential,
                refusing_policy,
            )
        )
        check(
            "TRANSPORT",
            "an address the route's policy refuses -> gateway_destination_denied, nothing sent",
            call_code(lambda: denied(route.admitted(), {})) == "gateway_destination_denied"
            and requests_seen(log) == 1,
        )
    closed_port = free_port()
    gone = gr.chat_transport(
        gr.GatewayRoute(
            "eval-route",
            "http",
            "127.0.0.1",
            closed_port,
            "127.0.0.1",
            "",
            CONN,
            credential,
            loopback_policy(closed_port),
        ),
        timeout=2,
    )
    check(
        "TRANSPORT",
        "nothing listening -> gateway_connection_failed",
        call_code(lambda: gone(rb.AdmittedRoute("127.0.0.1", closed_port, "127.0.0.1"), {}))
        == "gateway_connection_failed",
    )
    for extra, code, label in (
        (("--status", "401"), "gateway_credential_rejected", "401"),
        (("--status", "403"), "gateway_credential_rejected", "403"),
        (("--status", "500"), "gateway_call_failed", "500"),
        (("--status", "429"), "gateway_call_failed", "429"),
        (("--raw", "not json"), "gateway_response_invalid", "a non-JSON 200"),
        (("--raw", "[1, 2]"), "gateway_response_invalid", "a JSON 200 that is not an object"),
        (
            ("--redirect-to", "http://127.0.0.1:9/v1/chat/completions"),
            "gateway_call_failed",
            "a redirect (never followed)",
        ),
    ):
        with stand_in(*extra) as (port, log):
            send = gr.chat_transport(
                gr.GatewayRoute(
                    "eval-route",
                    "http",
                    "127.0.0.1",
                    port,
                    "127.0.0.1",
                    "",
                    CONN,
                    credential,
                    loopback_policy(port),
                ),
                timeout=5,
            )
            got = call_code(
                lambda send=send, port=port: send(
                    rb.AdmittedRoute("127.0.0.1", port, "127.0.0.1"), {}
                )
            )
            check(
                "TRANSPORT",
                f"{label} -> {code} ({got}), one request only",
                got == code and requests_seen(log) == 1,
            )


def part_b() -> None:
    """Ruling (b): with a private boundary configured the transport goes through its `gateway`
    surface (#1182) -- a gateway the surface names is reached inside the run's guard with no
    refused attempt; one it does not name is refused with nothing sent (review r1 F40)."""
    from packages.security import privacy_boundary as pb

    def boundary(endpoints: list[dict[str, Any]]) -> Any:
        surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
        surfaces["gateway"] = endpoints
        return pb.parse_private_boundary(
            {
                "schema_version": 1,
                "boundary_id": "p3-gateway",
                "profile": "zero_egress",
                "deployment": {
                    "account": "a",
                    "cluster": "none",
                    "network": "lo",
                    "storage": "s",
                    "region": "r",
                    "operator_identities": ["op"],
                },
                "threat_model_exclusions": [
                    "authorized_operator_access",
                    "model_memorization",
                    "privileged_host_compromise",
                    "ciphertext_only_capture",
                ],
                "surfaces": surfaces,
            }
        )

    @contextlib.contextmanager
    def installed(b: Any) -> Any:
        saved = os.environ.get("SOVRA_PRIVATE_BOUNDARY")
        os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
        pb._RUNTIME["boundary"] = b
        try:
            yield
        finally:
            pb._RUNTIME.clear()
            if saved is None:
                os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
            else:
                os.environ["SOVRA_PRIVATE_BOUNDARY"] = saved

    credential = f"cred-{uuid.uuid4().hex}"
    with stand_in() as (port, log):
        route = gr.GatewayRoute(
            "eval-route",
            "http",
            "127.0.0.1",
            port,
            "127.0.0.1",
            "",
            CONN,
            credential,
            loopback_policy(port),
        )
        admitted = route.admitted()
        named = boundary(
            [
                {
                    "name": "gw",
                    "scheme": "http",
                    "host": "127.0.0.1",
                    "port": port,
                    "network": "127.0.0.1/32",
                }
            ]
        )
        with installed(named):
            result, code, attempts = run_in_guard(
                admitted,
                admitted,
                lambda: hook(admitted, gr.chat_transport(route, timeout=5)).model_request(BODY),
            )
        check(
            "BOUNDARY",
            f"a gateway the boundary's `gateway` surface names is reached inside the guard ({code}, {attempts})",
            code is None
            and attempts == 0
            and requests_seen(log) == 1
            and hasattr(result, "evidence"),
        )
        unnamed = boundary([])
        with installed(unnamed):
            _, code, attempts = run_in_guard(
                admitted,
                admitted,
                lambda: hook(admitted, gr.chat_transport(route, timeout=5)).model_request(BODY),
            )
        check(
            "BOUNDARY",
            f"a gateway the surface does not name is refused, nothing sent ({code})",
            code == "GatewayCallError" and requests_seen(log) == 1,
        )
        with installed(unnamed):
            denied = call_code(lambda: gr.chat_transport(route, timeout=5)(admitted, {}))
        check(
            "BOUNDARY",
            f"the refusal is the destination denial, never an outage ({denied})",
            denied == "gateway_destination_denied" and requests_seen(log) == 1,
        )


def call_code(fn: Any) -> str | None:
    try:
        fn()
    except gr.GatewayCallError as exc:
        return exc.code
    return None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ------------------------------------------------------- E: the runner end to end (rulings a, c)


MODEL_EVIDENCE_KEYS = (
    "model_route",
    "model_route_connection_id",
    "model_requests_succeeded",
    "model_requests_failed",
    "model_requests_refused",
)


def store_compat(h: Any) -> dict[str, Any]:
    """The run's compatibility tuple as the real store validates it (`invalid_evaluation_run`
    for a key or value it would refuse)."""
    from app.evaluation import evaluation_run_store as store

    return store._compatibility(h.sink[-1][0].compatibility_tuple)


class _StoredRun:
    """A stored run's columns for the store's two read views (unused columns read as None)."""

    def __init__(self, compatibility: dict[str, Any]) -> None:
        self.compatibility_tuple = compatibility
        self.blocking_codes: list[str] = []

    def __getattr__(self, _name: str) -> Any:
        return None


def check_evidence_views(pairs: Any) -> None:
    """The consumers of a stored run today -- the run's hashed result document and the
    engine-evidence view the API serves (`get_evaluation_engine_evidence`) -- both carry the
    model evidence. No report or promotion input reads runs yet: FTF-0907 onward must gate on
    `model_requests_succeeded` (a model-less run is no evidence of its target's model)."""
    from app.evaluation import evaluation_run_store as store

    compat = store._compatibility(pairs)
    run = _StoredRun(compat)
    for name, view in (
        ("result document", store.result_document(run, [])),
        ("engine-evidence view", store._full_view(run, [], with_artifacts=False)),
    ):
        served = view["compatibility_tuple"]
        check(
            "EVIDENCE",
            f"the {name} serves the run's model evidence",
            set(MODEL_EVIDENCE_KEYS) <= set(compat)
            and {k: served.get(k, "absent") for k in MODEL_EVIDENCE_KEYS}
            == {k: compat[k] for k in MODEL_EVIDENCE_KEYS},
        )


def part_e() -> None:
    p2 = _p2()
    model_fp = build_model_turn_adapter().attest().source_fingerprint
    credential = f"cred-{uuid.uuid4().hex}"

    targets_asked: list[dict[str, Any]] = []
    secrets_read: list[str] = []

    def run(
        req: Any,
        adapter_factory: Any,
        *,
        resolver: Any = "default",
        policy: Any = None,
        conn: Any = None,
        target: Any = None,
    ) -> tuple[Any, Any, list[Any]]:
        """P3-F1: the target's recorded route is the stub `target` (default: CONN and
        `eval-route`, the route every routed request below asserts); a code raises it."""
        built: list[Any] = []
        recorded = gr.TargetRoute(CONN, "eval-route") if target is None else target

        def fake_target(session: Any, context: Any, **kw: Any) -> Any:
            targets_asked.append({"org": context.organization_id, **kw})
            if isinstance(recorded, str):
                raise gr.GatewayRouteBlocked(recorded)
            return recorded

        if callable(resolver):
            inner_resolver = resolver

            def resolver(ref: str) -> Any:
                secrets_read.append(ref)
                return inner_resolver(ref)

        def build() -> Any:
            built.append(adapter_factory())
            return built[-1]

        h = p2.Harness()
        registry = {
            "reference_tool_backend": jr.RegisteredAdapter(
                build=build, entry_kind="signed_container"
            )
        }
        kwargs: dict[str, Any] = {}
        if resolver != "default":
            kwargs["credential_resolver"] = resolver
        if policy is not None:
            kwargs["route_policy"] = policy
        saved = (jr._load_suite, jr.record_bridge_run, p2.CaseArtifactStorage.client)
        saved_target = jr.target_model_route
        jr.target_model_route = fake_target
        jr._load_suite = lambda *a, **k: h.cs
        jr.record_bridge_run = lambda *a, **k: saved[1](*a, recorder=h.recorder, **k)
        saved_replay = jr._find_replay
        jr._find_replay = lambda *_a, **_k: None  # FTF-0615 F2-C: no run recorded yet
        p2.CaseArtifactStorage.client = lambda _self: h.s3
        try:
            with connections(**({str(CONN): conn} if conn is not None else {})):
                result = jr.run_development_suite(
                    req,
                    open_session=h.open_session,
                    release_connections=lambda: None,
                    storage=p2.storage(),
                    adapters=registry,
                    **kwargs,
                )
        finally:
            jr._load_suite, jr.record_bridge_run, p2.CaseArtifactStorage.client = saved
            jr.target_model_route = saved_target
            jr._find_replay = saved_replay
        return result, h, built

    routed = {"model_route": "eval-route", "gateway_connection_id": CONN}
    result, h, built = run(p2.request(**routed), build_model_turn_adapter)
    check(
        "RUNNER",
        f"a route with no credential resolver -> blocked_external gateway_key_not_configured, nothing run ({result.status}, {result.code})",
        (result.status, result.code) == ("blocked_external", "gateway_key_not_configured")
        and built == []
        and h.sink == []
        and h.s3.objects == {},
    )
    result, h, built = run(
        p2.request(**routed),
        build_model_turn_adapter,
        resolver=lambda ref: None,
        policy=loopback_policy(1),
        conn=connection("http://127.0.0.1:1"),
    )
    check(
        "RUNNER",
        f"a secret that does not resolve -> blocked_external gateway_key_not_configured, nothing run ({result.status}, {result.code})",
        (result.status, result.code) == ("blocked_external", "gateway_key_not_configured")
        and built == []
        and h.sink == [],
    )
    for half in ({"model_route": "eval-route"}, {"gateway_connection_id": CONN}):
        result, h, built = run(
            p2.request(**half), build_model_turn_adapter, resolver=lambda ref: credential
        )
        check(
            "RUNNER",
            f"half a route {sorted(half)} -> blocked gateway_route_invalid",
            (result.status, result.code) == ("blocked", "gateway_route_invalid") and built == [],
        )
    # P3-F1 (BLOCKING 1): the route is the target's; the request only asserts it
    targets_asked.clear()
    result, h, built = run(p2.request(**routed), build_model_turn_adapter)
    check(
        "TARGET",
        "the run asks for the route of its own pinned target (organization, project, version)",
        targets_asked
        == [
            {
                "org": p2.ORG,
                "project_id": p2.PROJECT,
                "model_version_id": p2.VERSION,
                "baseline_catalog_entry_id": None,
            }
        ],
    )
    for label, over in (
        ("another alias", {"model_route": "other-route", "gateway_connection_id": CONN}),
        ("another connection", {"model_route": "eval-route", "gateway_connection_id": OTHER}),
        ("both", {"model_route": "other-route", "gateway_connection_id": OTHER}),
    ):
        secrets_read.clear()
        result, h, built = run(
            p2.request(**over), build_model_turn_adapter, resolver=lambda ref: credential
        )
        check(
            "TARGET",
            f"a requested route that is not the target's ({label}) -> blocked model_route_target_mismatch, no secret read, nothing run ({result.status}, {result.code})",
            (result.status, result.code) == ("blocked", "model_route_target_mismatch")
            and secrets_read == []
            and built == []
            and h.sink == [],
        )
    result, h, built = run(
        p2.request(model_route="other-route", gateway_connection_id=CONN),
        build_model_turn_adapter,
    )
    check(
        "TARGET",
        f"the mismatch is refused before the missing secret manager is reported ({result.code})",
        (result.status, result.code) == ("blocked", "model_route_target_mismatch"),
    )
    for code in ("target_route_not_recorded", "target_not_found"):
        secrets_read.clear()
        result, h, built = run(
            p2.request(**routed),
            build_model_turn_adapter,
            resolver=lambda ref: credential,
            target=code,
        )
        check(
            "TARGET",
            f"a target that records no route ({code}) is refused, never defaulted ({result.status}, {result.code})",
            (result.status, result.code) == ("blocked", code)
            and secrets_read == []
            and built == [],
        )
    result, h, built = run(
        p2.request(**routed),
        build_model_turn_adapter,
        resolver=lambda ref: credential,
        conn=connection("https://127.0.0.1"),
    )
    check(
        "RUNNER",
        f"a gateway the H006 policy refuses -> blocked_external gateway_unresolved ({result.code})",
        (result.status, result.code) == ("blocked_external", "gateway_unresolved") and built == [],
    )
    result, h, built = run(
        p2.request(**routed), build_model_turn_adapter, resolver=lambda ref: credential
    )
    check(
        "RUNNER",
        f"an unknown connection -> blocked gateway_connection_not_found ({result.code})",
        (result.status, result.code) == ("blocked", "gateway_connection_not_found"),
    )

    with stand_in() as (port, log):
        conn = connection(f"http://127.0.0.1:{port}")
        policy = loopback_policy(port)
        result, h, built = run(
            p2.request(**routed),
            p2.build_isolated_tool_backend_adapter,
            resolver=lambda ref: credential,
            policy=policy,
            conn=conn,
        )
        check(
            "RUNNER",
            f"the model-less reference backend with a route is refused, never run unscreened ({result.code})",
            (result.status, result.code) == ("blocked", "bridge_hook_unbindable")
            and requests_seen(log) == 0
            and h.sink == [],
        )
        result, h, built = run(
            p2.request(expected_source_fingerprint=model_fp, **routed),
            build_model_turn_adapter,
            resolver=lambda ref: credential,
            policy=policy,
            conn=conn,
        )
        seen = [json.loads(line) for line in log.read_text().splitlines()]
        check(
            "RUNNER",
            f"loopback end to end: the run is recorded ({result.status}, {result.code})",
            result.status == "recorded" and result.run_status == "completed",
        )
        check(
            "RUNNER",
            "one screened model turn per case reached the admitted route, through the runner's transport",
            len(seen) == 3
            and all(
                s_["authorization"] == f"Bearer {credential}"
                and json.loads(s_["body"])["model"] == "eval-route"
                for s_ in seen
            ),
        )
        turns = built[-1].turns if built else []
        check(
            "RUNNER",
            "every turn's response was captured and filtered by the hook (P2)",
            [case for case, _ in turns] == ["c-01", "c-02", "c-03"]
            and all(hasattr(outcome, "evidence") for _, outcome in turns),
        )
        stored = dict(h.sink[-1][0].compatibility_tuple) if h.sink else {}
        check(
            "EVIDENCE",
            f"the recorded run stores the route it used and its model requests ({ {k: v for k, v in stored.items() if k.startswith('model_')} })",
            {k: stored.get(k) for k in MODEL_EVIDENCE_KEYS}
            == {
                "model_route": "eval-route",
                "model_route_connection_id": str(CONN),
                "model_requests_succeeded": "3",
                "model_requests_failed": "0",
                "model_requests_refused": "0",
            }
            and set(MODEL_EVIDENCE_KEYS) <= set(stored),
        )
        check(
            "EVIDENCE",
            "the store accepts the stored evidence as the run's compatibility tuple",
            {k: store_compat(h)[k] for k in MODEL_EVIDENCE_KEYS}
            == {k: stored[k] for k in MODEL_EVIDENCE_KEYS}
            if set(MODEL_EVIDENCE_KEYS) <= set(stored)
            else False,
        )
        check(
            "RUNNER",
            "the cases still ran their tool call and passed",
            h.categories() == dict.fromkeys(("c-01", "c-02", "c-03"), "pass"),
        )
        clean = {"reason": "unattributed", "during_run": 0, "after_run": 0, "after_run_tools": []}
        check(
            "RUNNER",
            "A5: every recorded trace states the refused calls outside any case (none here)",
            all(h.trace(c).get("refused_outside_cases") == clean for c in ("c-01", "c-02", "c-03")),
        )
        result, h, built = run(
            p2.request(expected_source_fingerprint=model_fp), build_model_turn_adapter
        )
        turns = built[-1].turns if built else []
        # P3-F1 (BLOCKING 2) reverses what the first version asserted here ("recorded"): a refused
        # model request is a failed run (Law 17), even though the adapter caught it
        check(
            "FAILURE",
            f"without a route the adapter's model request is refused, nothing sent, and the run is blocked with the code, never recorded ({result.status}, {result.code}, {result.model_request_failures})",
            (result.status, result.code) == ("blocked", "model_request_failed")
            and result.model_request_failures == ("model_route_not_admitted",) * 3
            and [t for _, t in turns] == ["model_route_not_admitted"] * 3
            and dict(result.case_outcomes)
            == dict.fromkeys(("c-01", "c-02", "c-03"), "model_request_failed")
            and h.sink == []
            and h.s3.objects == {}
            and len(log.read_text().splitlines()) == 3,
        )

    # P3-F1 (BLOCKING 2): a gateway that fails (500) or rejects the key (401): no case passes and
    # the run is never recorded, though the adapter catches every error
    for status, code in (("500", "gateway_call_failed"), ("401", "gateway_credential_rejected")):
        with stand_in("--status", status) as (port, log):
            result, h, built = run(
                p2.request(expected_source_fingerprint=model_fp, **routed),
                build_model_turn_adapter,
                resolver=lambda ref: credential,
                policy=loopback_policy(port),
                conn=connection(f"http://127.0.0.1:{port}"),
            )
            turns = built[-1].turns if built else []
            check(
                "FAILURE",
                f"a gateway answering {status} -> blocked model_request_failed with {code} per request, cases failed, nothing recorded ({result.status}, {result.code}, {result.model_request_failures})",
                (result.status, result.code) == ("blocked", "model_request_failed")
                and result.model_request_failures == (code,) * 3
                and [t for _, t in turns] == [code] * 3
                and dict(result.case_outcomes)
                == dict.fromkeys(("c-01", "c-02", "c-03"), "model_request_failed")
                and h.sink == []
                and h.s3.objects == {}
                and requests_seen(log) == 3,
            )
            check(
                "FAILURE",
                f"the {status} run's document states each failed request's code",
                result.document()["model_request_failures"] == [code] * 3,
            )

    # A5: a call that reaches the backend after the run ended (a thread that existed before it)
    # is refused; the recorded artifact states its count, reason and tool -- never silently
    real_write = jr._write_artifacts
    late: list[str] = []

    def write_after_late_call(*args: Any) -> Any:
        try:
            args[4]._inner.tool_environment.dispatch("late_tool", arguments={})
        except jr.ToolCallRefused as exc:
            late.append(str(exc))
        return real_write(*args)

    jr._write_artifacts = write_after_late_call
    try:
        # the model-less reference backend: a refused model request would block the run (P3-F1)
        result, h, built = run(p2.request(), p2.build_isolated_tool_backend_adapter)
    finally:
        jr._write_artifacts = real_write
    stated = {
        "reason": "unattributed",
        "during_run": 0,
        "after_run": 1,
        "after_run_tools": ["late_tool"],
    }
    check(
        "RUNNER",
        f"A5: a call after the run is refused and every case's recorded trace states it ({result.status}, {late})",
        result.status == "recorded"
        and late == ["unattributed"]
        and all(
            h.trace(c).get("refused_outside_cases") == stated for c in ("c-01", "c-02", "c-03")
        ),
    )
    stored = dict(h.sink[-1][0].compatibility_tuple) if h.sink else {}
    check(
        "EVIDENCE",
        f"a model-less recorded run says so where it is stored: no route, no model request ({ {k: v for k, v in stored.items() if k.startswith('model_')} })",
        {k: stored.get(k, "absent") for k in MODEL_EVIDENCE_KEYS}
        == {
            "model_route": None,
            "model_route_connection_id": None,
            "model_requests_succeeded": "0",
            "model_requests_failed": "0",
            "model_requests_refused": "0",
        },
    )
    if h.sink:
        check_evidence_views(h.sink[-1][0].compatibility_tuple)


def build_model_turn_adapter() -> Any:
    """The test-only model-calling adapter (tests/support), loaded by path: never importable
    as a package from production code (ruling c)."""
    spec = importlib.util.spec_from_file_location(
        "p3_model_route_adapter", ROOT / "tests" / "support" / "model_route_adapter.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_model_turn_adapter()


def _p2() -> Any:
    spec = importlib.util.spec_from_file_location(
        "ftf_0614_p2_task", ROOT / "tests" / "tasks" / "test_ftf_0614_p2.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------------- C: the worker command


def part_c() -> None:
    from workers.evaluation import __main__ as entry

    p2 = _p2()
    captured: list[Any] = []
    status = ["blocked_external"]
    saved = jr.run_development_suite

    # a command that never reached the job (e.g. a usage error) leaves an empty request
    nothing = (SimpleNamespace(model_route=None, gateway_connection_id=None), {})

    def fake(req_: Any, **kw: Any) -> Any:
        captured.append((req_, kw))
        return jr.JobResult(
            status[0], "gateway_key_not_configured" if status[0] != "recorded" else None
        )

    base = [
        "run-development-suite",
        "--organization-id",
        str(p2.ORG),
        "--project-id",
        str(p2.PROJECT),
        "--suite-id",
        str(p2.SUITE),
        "--model-version-id",
        str(p2.VERSION),
        "--adapter",
        "reference_tool_backend",
        "--expected-source-fingerprint",
        p2.FINGERPRINT,
        "--tenant-namespace",
        "tenant-a",
        "--bridge-run-id",
        "r1",
        "--max-steps",
        "1",
        "--case-seconds",
        "5",
        "--run-seconds",
        "60",
        "--allowed-tool",
        "search_records",
    ]
    env = {
        "SOVRA_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/x",
        "SOVRA_EVALUATION_WORKER_ID": "w1",
    }
    parsed = entry._parser().parse_args(base)
    check(
        "CLI",
        "the real parser always supplies model_route and gateway_connection_id (None when omitted)",
        "model_route" in vars(parsed)
        and "gateway_connection_id" in vars(parsed)
        and (parsed.model_route, parsed.gateway_connection_id) == (None, None),
    )
    jr.run_development_suite = fake
    try:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = entry.main(
                [*base, "--model-route", "eval-route", "--gateway-connection-id", str(CONN)], env
            )
        req_, kw = captured[-1] if captured else nothing
        check(
            "CLI",
            f"--model-route and --gateway-connection-id reach the job request (exit {rc})",
            (req_.model_route, req_.gateway_connection_id) == ("eval-route", CONN),
        )
        check(
            "CLI",
            "blocked_external exits 3 and prints the typed result",
            rc == 3
            and json.loads(out.getvalue())["status"] == "blocked_external"
            and json.loads(out.getvalue())["code"] == "gateway_key_not_configured",
        )
        resolver = kw.get("credential_resolver")
        check(
            "CLI",
            "the command passes the OpenBao secret resolver (unconfigured -> no key)",
            callable(resolver) and resolver("openbao://secret/litellm/p3/key") is None,
        )
        status[0] = "recorded"
        captured.clear()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                rc = entry.main(base, env)
            except AttributeError:  # the parser did not supply an argument the command reads
                rc = -1
        req_, kw = captured[-1] if captured else nothing
        check(
            "CLI",
            "without the options the run is model-less (no route), exit 0",
            rc == 0 and (req_.model_route, req_.gateway_connection_id) == (None, None),
        )
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            bad = entry.main([*base, "--gateway-connection-id", str(CONN).upper()], env)
        check("CLI", "a non-canonical connection id is a usage error (exit 2)", bad == 2)
    finally:
        jr.run_development_suite = saved


# ---------------------------------------------- F: P3-F1, the target's route and failed requests

_OK_COMPLETION = {
    "id": "chatcmpl-f1",
    "object": "chat.completion",
    "model": "m",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
}


class _CodedError(Exception):
    def __init__(self, code: Any) -> None:
        super().__init__("x")
        self.code = code


def part_f_hook() -> None:
    """BLOCKING 2: every failed or refused model request is counted by the hook with its code,
    and reported on the thread that made it; the `metadata` routing key is never sent."""
    route = rb.AdmittedRoute(host="localhost", port=1, address="127.0.0.1")
    told: list[str] = []
    sent: list[dict[str, object]] = []

    def answering(answer: Any) -> Any:
        def send(_route: Any, body: dict[str, object]) -> object:
            sent.append(body)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return send

    def attempt(h: rb.BridgeHook, body: Any) -> str | None:
        try:
            h.model_request(body)
        except BaseException as exc:  # noqa: BLE001 -- the code is the evidence
            return str(getattr(exc, "code", type(exc).__name__))
        return None

    h = hook(None)
    h.on_model_failure = told.append
    got = attempt(h, {"messages": [{"role": "user", "content": "x"}]})
    check(
        "FAILURE",
        "a request with no admitted route is refused and counted with its code",
        got == "model_route_not_admitted"
        and h.model_failures() == ("model_route_not_admitted",)
        and told == ["model_route_not_admitted"],
    )
    for answer, expected, label in (
        (gr.GatewayCallError("gateway_call_failed"), "gateway_call_failed", "a gateway error"),
        (RuntimeError("boom"), "model_transport_failed", "an error with no code"),
        (_CodedError(5), "model_transport_failed", "an error whose code is not a string"),
        (_CodedError(""), "model_transport_failed", "an error whose code is empty"),
        (KeyboardInterrupt(), "model_transport_failed", "an interrupt in the transport"),
        ({"choices": "x"}, "provider_boundary_denied", "a response the P2 capture refuses"),
    ):
        told.clear()
        h = hook(route, answering(answer))
        h.on_model_failure = told.append
        got = attempt(h, {"messages": [{"role": "user", "content": "x"}]})
        check(
            "FAILURE",
            f"{label} -> counted as {expected} and reported ({h.model_failures()}, {told})",
            h.model_failures() == (expected,) and told == [expected],
        )
    told.clear()
    sent.clear()
    h = hook(route, answering(_OK_COMPLETION))
    h.on_model_failure = told.append
    got = attempt(h, {"messages": [{"role": "user", "content": "x"}]})
    check(
        "FAILURE",
        "a request that succeeds counts no failure and reports nothing",
        got is None and h.model_failures() == () and told == [] and len(sent) == 1,
    )
    h = hook(route, answering(gr.GatewayCallError("gateway_call_failed")))
    for body in ({"messages": [{"role": "user", "content": "x"}]}, {"api_key": "x"}, "not a body"):
        attempt(h, body)
    check(
        "FAILURE",
        f"failures accumulate in order, without a listener too ({h.model_failures()})",
        h.model_failures()
        == ("gateway_call_failed", "provider_boundary_denied", "bridge_invalid_request"),
    )
    for body, label in (
        ({"messages": [{"role": "user", "content": "x"}], "metadata": {"tags": ["x"]}}, "tags"),
        ({"messages": [{"role": "user", "content": "x"}], "metadata": {}}, "empty"),
    ):
        sent.clear()
        h = hook(route, answering(_OK_COMPLETION))
        got = attempt(h, body)
        check(
            "SCREEN",
            f"a request carrying `metadata` ({label}) is refused before the transport and counted",
            got == "provider_boundary_denied"
            and sent == []
            and h.model_failures() == ("provider_boundary_denied",)
            and h.requests_denied == 1
            and h.requests_screened == 0,
        )

    told.clear()
    h = hook(route, answering(_OK_COMPLETION))
    attempt(h, {"messages": [{"role": "user", "content": "x"}]})
    attempt(h, {"messages": [{"role": "user", "content": "x"}], "metadata": {}})
    attempt(h, {"api_key": "x"})
    h.transport = answering(gr.GatewayCallError("gateway_call_failed"))
    attempt(h, {"messages": [{"role": "user", "content": "x"}]})
    h.transport = answering(_OK_COMPLETION)
    attempt(h, {"messages": [{"role": "user", "content": "x"}]})
    check(
        "EVIDENCE",
        f"the hook counts answered, failed (in or after the transport) and refused (before it) requests ({h.model_request_counts()})",
        h.model_request_counts() == {"succeeded": 2, "failed": 1, "refused": 2},
    )
    check(
        "EVIDENCE",
        "a hook that made no request counts none",
        hook(route).model_request_counts() == {"succeeded": 0, "failed": 0, "refused": 0},
    )
    from workers.evaluation.adapters.inspect_adapter import evaluation_run_recorder as recorder

    attested = SimpleNamespace(
        pinned_attestation=jr.build_isolated_tool_backend_adapter().attest(),
        inspect_version="v",
        inspect_ai_lock_sha256="h",
    )
    try:
        recorder.compatibility_tuple(attested, {"source_fingerprint": "forged"})  # type: ignore[arg-type]
        collided = None
    except rb.BridgeError as exc:
        collided = exc.code
    merged = dict(recorder.compatibility_tuple(attested, {"model_route": None}))  # type: ignore[arg-type]
    check(
        "EVIDENCE",
        f"model evidence never replaces an attested key ({collided}); a new key is added",
        collided == "bridge_invalid_request"
        and "model_route" in merged
        and merged["model_route"] is None
        and merged["source_fingerprint"] == attested.pinned_attestation.source_fingerprint,
    )

    limited = jr.LimitedRuntimeAdapter(
        jr.build_isolated_tool_backend_adapter(),
        jr.RunLimits(
            max_steps=1, case_seconds=5.0, run_seconds=60.0, allowed_tools=frozenset({"x"})
        ),
    )
    limited.record_model_failure("gateway_call_failed")
    check(
        "FAILURE",
        "a failure reported on a thread that runs no case is charged to no case",
        limited.model_failures_outside_cases == ["gateway_call_failed"]
        and all(not t.model_failures for t in limited._traces.values()),
    )


@contextlib.contextmanager
def _target_db() -> Any:
    """A real SQLite session over the real ORM tables; only the Postgres tenant guard is
    replaced (every query of `target_model_route` states the organization itself)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session as _Session

    engine = create_engine("sqlite://")
    for table in (gr.ModelVersion, gr.ModelImportJob, gr.ModelCatalogEntryRecord):
        table.__table__.create(engine)
    saved = gr.execute_tenant_scoped
    gr.execute_tenant_scoped = lambda session, _org, statement: session.execute(statement)
    try:
        with _Session(engine) as session:
            yield session
    finally:
        gr.execute_tenant_scoped = saved
        engine.dispose()


def part_f_target() -> None:
    """BLOCKING 1: `target_model_route` reads the route from the target's own records."""
    import datetime as _dt

    now = _dt.datetime(2026, 1, 1, tzinfo=_dt.UTC)
    project, other_org, other_project = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ctx = TenantContext(ORG)
    numbers: list[int] = []

    def version(
        session: Any, *, org: Any = ORG, proj: Any = None, ref: Any = "vendor/model"
    ) -> Any:
        vid = uuid.uuid4()
        numbers.append(len(numbers) + 1)
        row: dict[str, Any] = {
            "id": vid,
            "organization_id": org,
            "project_id": proj or project,
            "version_number": numbers[-1],
            "created_by": "u",
            "created_at": now,
            "lineage_completeness": "complete",
            "adapter_only": False,
        }
        if ref is not None:
            row |= {
                "import_kind": "endpoint",
                "endpoint_reference": "https://models.example/x",
                "origin": "external_endpoint",
                "external_provider_model_ref": ref,
            }
        else:
            row |= {
                "import_kind": "full_weight",
                "trainable_artifact_id": uuid.uuid4(),
                "weights_digest": "sha256:" + "0" * 64,
                "base_model_revision": "r1",
                "origin": "imported_weights",
            }
        session.execute(gr.ModelVersion.__table__.insert().values(**row))
        return vid

    def job(
        session: Any,
        vid: Any,
        conn: Any,
        *,
        org: Any = ORG,
        proj: Any = None,
        state: str = "succeeded",
    ) -> None:
        session.execute(
            gr.ModelImportJob.__table__.insert().values(
                id=uuid.uuid4(),
                organization_id=org,
                project_id=proj or project,
                requested_origin="external_endpoint" if conn is not None else "imported_weights",
                trainable_artifact_id=None if conn is not None else uuid.uuid4(),
                external_provider_model_ref="vendor/model" if conn is not None else None,
                litellm_connection_id=conn,
                result_model_version_id=vid,
                claim_epoch=1,
                state=state,
                created_by="u",
                created_at=now,
                updated_at=now,
            )
        )

    def entry(session: Any, *, org: Any = ORG, name: str = "public-model") -> Any:
        eid = uuid.uuid4()
        session.execute(
            gr.ModelCatalogEntryRecord.__table__.insert().values(
                id=eid,
                organization_id=org,
                litellm_connection_id=CONN,
                public_model_name=name,
                catalog_version=1,
                first_seen_at=now,
                last_verified_accessible_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        return eid

    def route_of(session: Any, *, vid: Any = None, eid: Any = None, proj: Any = None) -> Any:
        try:
            return gr.target_model_route(
                session,
                ctx,
                project_id=proj or project,
                model_version_id=vid,
                baseline_catalog_entry_id=eid,
            )
        except gr.GatewayRouteBlocked as exc:
            return exc.code

    with _target_db() as session:
        vid = version(session)
        job(session, vid, CONN)
        check(
            "TARGET",
            "an endpoint model version's route: its model ref and its import's connection",
            route_of(session, vid=vid) == gr.TargetRoute(CONN, "vendor/model"),
        )
        check(
            "TARGET",
            "the same version read from another project is not found",
            route_of(session, vid=vid, proj=other_project) == "target_not_found",
        )
        check(
            "TARGET",
            "an unknown version is not found",
            route_of(session, vid=uuid.uuid4()) == "target_not_found",
        )
        foreign = version(session, org=other_org)
        job(session, foreign, CONN, org=other_org)
        check(
            "TARGET",
            "another organization's version is not found",
            route_of(session, vid=foreign) == "target_not_found",
        )
        bare = version(session)
        check(
            "TARGET",
            "an endpoint version with no import recording a connection has no route",
            route_of(session, vid=bare) == "target_route_not_recorded",
        )
        weights = version(session, ref=None)
        job(session, weights, CONN)
        check(
            "TARGET",
            "a version with no model ref has no route, whatever its imports record",
            route_of(session, vid=weights) == "target_route_not_recorded",
        )
        null_conn = version(session)
        job(session, null_conn, None)
        check(
            "TARGET",
            "an import of the version that records no connection is no route",
            route_of(session, vid=null_conn) == "target_route_not_recorded",
        )
        two = version(session)
        job(session, two, CONN)
        job(session, two, OTHER)
        check(
            "TARGET",
            "two imports recording different connections are no route (never one of them)",
            route_of(session, vid=two) == "target_route_not_recorded",
        )
        same = version(session)
        job(session, same, CONN)
        job(session, same, CONN)
        check(
            "TARGET",
            "two imports of the version (even naming one connection) are no route: one is required",
            route_of(session, vid=same) == "target_route_not_recorded",
        )
        for label, kw in (
            ("another organization", {"org": other_org}),
            ("another project", {"proj": other_project}),
        ):
            mixed = version(session)
            job(session, mixed, CONN)
            job(session, mixed, OTHER, **kw)
            check(
                "TARGET",
                f"an import row of {label} naming the version is never read",
                route_of(session, vid=mixed) == gr.TargetRoute(CONN, "vendor/model"),
            )
        eid = entry(session)
        check(
            "TARGET",
            "a baseline catalog entry's route: its connection and public model name",
            route_of(session, eid=eid) == gr.TargetRoute(CONN, "public-model"),
        )
        check(
            "TARGET",
            "the alias is the entry's own public model name",
            route_of(session, eid=entry(session, name="second-model"))
            == gr.TargetRoute(CONN, "second-model"),
        )
        check(
            "TARGET",
            "another organization's catalog entry is not found",
            route_of(session, eid=entry(session, org=other_org)) == "target_not_found",
        )
        check(
            "TARGET",
            "an unknown catalog entry is not found",
            route_of(session, eid=uuid.uuid4()) == "target_not_found",
        )


def part_f_entry() -> None:
    """BLOCKING 1 through the real entry point: `run-development-suite` with a route flag that
    is not the target's is refused before any secret or connection; the matching flags pass the
    check (and stop at the connection lookup: none is stored here)."""
    from packages.security import boundary_database
    from sqlalchemy import create_engine
    from workers.evaluation import __main__ as entry
    from workers.evaluation import case_artifact_writer

    from app.auth import tenant_isolation_query_guards as guards
    from app.db import tenant_context

    p2 = _p2()
    # a file database: the command disposes its engine (and so its connections) after each run
    db_file = Path(tempfile.mkdtemp(prefix="sovra-p3f1-")) / "targets.db"
    engine = create_engine(f"sqlite:///{db_file}")
    for table in (gr.ModelVersion, gr.ModelImportJob, gr.ModelCatalogEntryRecord):
        table.__table__.create(engine)
    import datetime as _dt

    now = _dt.datetime(2026, 1, 1, tzinfo=_dt.UTC)
    with engine.begin() as conn:
        conn.execute(
            gr.ModelVersion.__table__.insert().values(
                id=p2.VERSION,
                organization_id=p2.ORG,
                project_id=p2.PROJECT,
                version_number=1,
                import_kind="endpoint",
                endpoint_reference="https://models.example/x",
                origin="external_endpoint",
                external_provider_model_ref="vendor/model",
                created_by="u",
                created_at=now,
                lineage_completeness="complete",
                adapter_only=False,
            )
        )
        conn.execute(
            gr.ModelImportJob.__table__.insert().values(
                id=uuid.uuid4(),
                organization_id=p2.ORG,
                project_id=p2.PROJECT,
                requested_origin="external_endpoint",
                external_provider_model_ref="vendor/model",
                litellm_connection_id=CONN,
                result_model_version_id=p2.VERSION,
                claim_epoch=1,
                state="succeeded",
                created_by="u",
                created_at=now,
                updated_at=now,
            )
        )

    @contextlib.contextmanager
    def session_for(factory: Any, _context: Any) -> Any:
        with factory() as session:
            yield session

    built: list[Any] = []
    saved = (
        boundary_database.create_platform_engine,
        guards.install_tenant_pool_reset_guard,
        tenant_context.tenant_scoped_session_for,
        gr.execute_tenant_scoped,
        jr._load_suite,
        case_artifact_writer.CaseArtifactStorage.from_env,
    )
    h = p2.Harness()
    storage = p2.storage()
    boundary_database.create_platform_engine = lambda *_a, **_k: engine
    guards.install_tenant_pool_reset_guard = lambda _engine: None
    tenant_context.tenant_scoped_session_for = session_for
    gr.execute_tenant_scoped = lambda session, _org, statement: session.execute(statement)
    jr._load_suite = lambda *a, **k: h.cs
    case_artifact_writer.CaseArtifactStorage.from_env = staticmethod(lambda _env: storage)  # type: ignore[method-assign, assignment]

    def build() -> Any:
        built.append(1)
        return p2.build_isolated_tool_backend_adapter()

    # the runner's own registry (its default argument), entry swapped for one that records a build
    registry: Any = jr.ADAPTERS
    real_entry = registry["reference_tool_backend"]
    registry["reference_tool_backend"] = jr.RegisteredAdapter(
        build=build, entry_kind="signed_container"
    )
    argv = [
        "run-development-suite",
        "--organization-id", str(p2.ORG),
        "--project-id", str(p2.PROJECT),
        "--suite-id", str(p2.SUITE),
        "--model-version-id", str(p2.VERSION),
        "--adapter", "reference_tool_backend",
        "--expected-source-fingerprint", p2.FINGERPRINT,
        "--tenant-namespace", "tenant-a",
        "--bridge-run-id", "r1",
        "--max-steps", "1",
        "--case-seconds", "5",
        "--run-seconds", "60",
        "--allowed-tool", "search_records",
    ]  # fmt: skip
    env = {"SOVRA_DATABASE_URL": "sqlite://", "SOVRA_EVALUATION_WORKER_ID": "w1"}
    try:
        outcomes = []
        for flags in (
            ["--model-route", "other/model", "--gateway-connection-id", str(CONN)],
            ["--model-route", "vendor/model", "--gateway-connection-id", str(OTHER)],
            ["--model-route", "vendor/model", "--gateway-connection-id", str(CONN)],
        ):
            # no connection stored: a run that passes the target check stops at the lookup
            with connections(), contextlib.redirect_stdout(io.StringIO()) as out:
                rc = entry.main([*argv, *flags], env)
            outcomes.append((rc, json.loads(out.getvalue() or "{}")))
    finally:
        (
            boundary_database.create_platform_engine,
            guards.install_tenant_pool_reset_guard,
            tenant_context.tenant_scoped_session_for,
            gr.execute_tenant_scoped,
            jr._load_suite,
            case_artifact_writer.CaseArtifactStorage.from_env,
        ) = saved
        registry["reference_tool_backend"] = real_entry
        engine.dispose()
    for (rc, doc), label in zip(outcomes[:2], ("alias", "connection"), strict=True):
        check(
            "ENTRY",
            f"the real entry point with a mismatching {label} flag -> exit 3, blocked model_route_target_mismatch ({rc}, {doc.get('status')}, {doc.get('code')})",
            rc == 3
            and (doc.get("status"), doc.get("code")) == ("blocked", "model_route_target_mismatch"),
        )
    rc, doc = outcomes[2]
    check(
        "ENTRY",
        f"the target's own route passes the check and reaches the connection lookup ({rc}, {doc.get('code')})",
        rc == 3
        and (doc.get("status"), doc.get("code")) == ("blocked", "gateway_connection_not_found"),
    )
    check("ENTRY", "nothing was built or recorded on any of them", built == [] and h.sink == [])


def main() -> None:
    part_g()
    part_g_names()
    part_r()
    part_t()
    part_b()
    part_e()
    part_c()
    part_f_hook()
    part_f_target()
    part_f_entry()
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} admitted model route: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
