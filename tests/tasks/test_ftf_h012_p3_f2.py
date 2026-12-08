"""FTF-H012-P3-F2 task proof: `urlopen_in_boundary` is bounded with and without a private
boundary.

With `SOVRA_PRIVATE_BOUNDARY` unset the call used to be plain `urllib.request.urlopen`, which
ignored `deadline` and `body_budget` and accepted `None` (FTF-H012-P3-F1 pre-review r1, finding
NO-BOUNDARY-UNBOUNDED: a header drip returned after 205 s). Control-plane ruling (option a):
the plain path gets the same bounds as every other outbound call.

  A  both modes: a header drip is aborted at the deadline (URLError over TimeoutError), never
     after the server's own pace; None, NaN, inf, 0, a negative or a bool deadline and anything
     but a BodyBudget are refused before any socket.
  N  the no-boundary path: a body past its total and a body under its floor are TimeoutError;
     a close-delimited body cut by the watchdog is never a clean end; a sized body cut short is
     IncompleteRead; a whole body, an exact sized read, a 404 (HTTPError) and a pause inside the
     read timeout after the header deadline all behave as urllib does; the response forwards
     urllib's own attributes.
  C  the callers that reach the plain path pass a finite deadline (none passes None).

Run: `python3 tests/tasks/test_ftf_h012_p3_f2.py` (no DB, no network: a loopback server).
"""

from __future__ import annotations

import ast
import math
import os
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security import outbound_guard as og  # noqa: E402
from packages.security import privacy_boundary as pb  # noqa: E402

FAILURES: list[str] = []
FAIL_FAST = os.environ.get("MUTATION_GATE_MUTANT") == "1"


def check(cid: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{cid}] {label}")
    if not ok:
        FAILURES.append(f"{cid}: {label}")
        if FAIL_FAST:
            sys.exit(1)


def outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except BaseException as exc:  # noqa: BLE001 -- the outcome under test
        return exc


class Hung(Exception):
    """A call still running at timed()'s limit: a bound that did not hold."""


def timed(call: Callable[[], Any], limit: float = 20.0) -> tuple[Any, float]:
    box: list[Any] = []
    started = time.monotonic()
    worker = threading.Thread(target=lambda: box.append(outcome(call)), daemon=True)
    worker.start()
    worker.join(limit)
    return (box[0] if box else Hung(f"still running after {limit:g} s")), time.monotonic() - started


# -- a real loopback server that drips ---------------------------------------------------------

BODY = b"x" * 200_000
SERVER_STATS = {"connections": 0}


class _Drip(socketserver.BaseRequestHandler):
    """/hdrip: the status line and headers one byte per 50 ms. /bdrip: the body one byte per
    100 ms. /cdrip: the same with no Content-Length. /slow: 10 bytes per 100 ms. /pause: a 1 s
    pause before the body. /short: 100 bytes of the declared body, then a close. /missing: 404.
    Anything else: the body at once."""

    def handle(self) -> None:
        SERVER_STATS["connections"] += 1
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            data += chunk
        mode = data.split(b" ", 2)[1].decode().rsplit("/", 1)[-1]
        head = (
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(BODY)).encode()
            + b"\r\nX-Probe: yes\r\nConnection: close\r\n\r\n"
        )
        try:
            if mode == "hdrip":
                for byte in head:
                    self.request.sendall(bytes([byte]))
                    time.sleep(0.05)
                self.request.sendall(BODY)
            elif mode in ("bdrip", "cdrip"):
                if mode == "cdrip":
                    head = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
                self.request.sendall(head)
                for byte in BODY:
                    self.request.sendall(bytes([byte]))
                    time.sleep(0.1)
            elif mode == "slow":
                self.request.sendall(head)
                for at in range(0, len(BODY), 10):
                    self.request.sendall(BODY[at : at + 10])
                    time.sleep(0.1)
            elif mode == "pause":
                self.request.sendall(head)
                time.sleep(1.0)
                self.request.sendall(BODY)
            elif mode == "nolen":
                self.request.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")
                time.sleep(0.3)
                self.request.sendall(BODY)
            elif mode == "to_drip":
                port = cast(tuple[str, int], self.server.server_address)[1]
                self.request.sendall(
                    b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: http://localhost:"
                    + str(port).encode()
                    + b"/hdrip\r\nConnection: close\r\n\r\n"
                )
            elif mode == "short":
                self.request.sendall(head + BODY[:100])
            elif mode == "missing":
                self.request.sendall(
                    b"HTTP/1.1 404 Not Found\r\nContent-Length: 4\r\nConnection: close\r\n\r\nnope"
                )
            else:
                self.request.sendall(head + BODY)
        except OSError:
            return


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


SERVER = _Server(("127.0.0.1", 0), _Drip)
PORT = SERVER.server_address[1]
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"
# The loopback server is reached directly, never through the environment's proxy.
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
EP = {
    "name": "drip",
    "scheme": "http",
    "host": "127.0.0.1",
    "port": PORT,
    "network": "127.0.0.1/32",
}


def _boundary() -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces["source"] = [EP]
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p3-f2",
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


def opener(boundary: Any, path: str, **kwargs: Any) -> Any:
    return pb.urlopen_in_boundary(
        urllib.request.Request(f"{BASE}/{path}"),
        boundary=boundary,
        surface="source",
        timeout=kwargs.pop("timeout", 5.0),
        **kwargs,
    )


def _drained(path: str, budget: og.BodyBudget) -> bytes:
    return drain(opener(None, path, body_budget=budget))


def drain(response: Any) -> bytes:
    with response:
        return bytes(response.read())


# -- A: both modes ------------------------------------------------------------------------------


def part_a() -> None:
    cid = "FTF-H012-P3-F2 A"
    for label, boundary in (("no boundary", None), ("a boundary", _boundary())):
        got, took = timed(partial(opener, boundary, "hdrip", deadline=0.5))
        check(
            cid,
            f"{label}: a header drip is aborted at the deadline, a URLError over a TimeoutError "
            f"({type(got).__name__}, {took:.2f} s)",
            isinstance(got, urllib.error.URLError)
            and isinstance(got.reason, TimeoutError)
            and took < 2.0,
        )
        before = SERVER_STATS["connections"]
        bad: tuple[Any, ...] = (None, math.nan, math.inf, 0, -1, True)
        kinds = [
            type(outcome(partial(opener, boundary, "fast", deadline=value))).__name__
            for value in bad
        ]
        not_budget = outcome(partial(opener, boundary, "fast", body_budget=(1.0, None, 20.0)))
        check(
            cid,
            f"{label}: an invalid deadline or body budget is refused before any socket "
            f"({kinds}, {type(not_budget).__name__})",
            kinds == ["InvalidBoundaryRequestError"] * len(bad)
            and type(not_budget) is pb.InvalidBoundaryRequestError
            and SERVER_STATS["connections"] == before,
        )


# -- N: the no-boundary path ----------------------------------------------------------------------


def part_n() -> None:
    cid = "FTF-H012-P3-F2 N"
    for path in ("bdrip", "cdrip"):
        got, took = timed(partial(_drained, path, og.BodyBudget(total_s=0.5)))
        check(
            cid,
            f"a {path} body past its total is a TimeoutError, never a short body "
            f"({type(got).__name__}, {took:.2f} s)",
            isinstance(got, TimeoutError) and took < 2.0,
        )
    floor = og.BodyBudget(total_s=30.0, min_rate_bps=1000, window_s=0.5)
    got, took = timed(lambda: drain(opener(None, "slow", body_budget=floor)))
    check(
        cid,
        f"a body under its floor is a TimeoutError long before its total ({type(got).__name__}, "
        f"{took:.2f} s)",
        isinstance(got, TimeoutError) and took < 3.0,
    )
    whole = outcome(lambda: drain(opener(None, "fast")))
    with opener(None, "fast") as sized:
        first = sized.read(10)
        status, header = sized.status, sized.headers.get("X-Probe")
    check(
        cid,
        f"a whole body is read whole, a sized read returns its size, and urllib's own "
        f"attributes are forwarded ({len(whole) if isinstance(whole, bytes) else whole!r}, "
        f"{len(first)}, {status}, {header})",
        whole == BODY and first == BODY[:10] and status == 200 and header == "yes",
    )
    cut = outcome(lambda: drain(opener(None, "short")))
    check(
        cid,
        f"a sized body cut short of its Content-Length is IncompleteRead ({type(cut).__name__})",
        isinstance(cut, og.IncompleteRead),
    )
    with opener(None, "short") as short_stream:
        short_part = short_stream.read(4096)
    check(
        cid,
        f"a sized read of a cut body returns what arrived, as urllib's own read does "
        f"({len(short_part)})",
        short_part == BODY[:100],
    )
    missing = outcome(lambda: opener(None, "missing"))
    check(
        cid,
        f"an error answer is urllib's HTTPError, as before ({type(missing).__name__}, "
        f"{getattr(missing, 'code', None)})",
        isinstance(missing, urllib.error.HTTPError) and missing.code == 404,
    )
    paused = outcome(lambda: drain(opener(None, "pause", timeout=3.0, deadline=0.6)))
    check(
        cid,
        f"a body that pauses past the header deadline but within the read timeout is read "
        f"whole ({type(paused).__name__})",
        paused == BODY,
    )
    # The header phase (connect included, before any socket a watchdog could abort) waits no
    # longer than the deadline.
    seen_timeouts: list[float] = []
    real_create = socket.create_connection

    def spy_create(address: Any, timeout: Any = None, *args: Any, **kwargs: Any) -> Any:
        seen_timeouts.append(timeout)
        return real_create(address, timeout, *args, **kwargs)

    socket.create_connection = spy_create
    try:
        outcome(lambda: drain(opener(None, "fast", timeout=5.0, deadline=0.7)))
    finally:
        socket.create_connection = real_create
    check(
        cid,
        f"the connect waits at most the deadline, not the read timeout ({seen_timeouts})",
        seen_timeouts == [0.7],
    )

    # A deadline that ran out during a slow name lookup (no socket yet for the watchdog to
    # shut) is honoured as soon as the socket exists (pre-review r1 PLAIN-DEADLINE-BEFORE-SOCKET).
    real_gai = socket.getaddrinfo

    def slow_gai(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.8)
        return real_gai(*args, **kwargs)

    socket.getaddrinfo = slow_gai
    try:
        got, took = timed(partial(opener, None, "hdrip", deadline=0.5))
    finally:
        socket.getaddrinfo = real_gai
    check(
        cid,
        f"a deadline spent during a slow lookup ends the call once the socket exists "
        f"({type(got).__name__}, {took:.2f} s)",
        isinstance(got, urllib.error.URLError)
        and isinstance(got.reason, TimeoutError)
        and took < 2.0,
    )
    # A redirect to another host that then drips is cut at the same deadline.
    got, took = timed(partial(opener, None, "to_drip", deadline=0.7))
    check(
        cid,
        f"a redirect to a dripping host is cut at the deadline ({type(got).__name__}, "
        f"{took:.2f} s)",
        isinstance(got, urllib.error.URLError)
        and isinstance(got.reason, TimeoutError)
        and took < 2.0,
    )
    # The watchdog and the caller race under one lock (FTF-H012-P3-F2 pre-review r1, finding
    # PLAIN-LATE-EXPIRY-TRUNCATION). A fire that lands between the answer and the caller's
    # finish is a deadline failure; a callback still in flight after the finish does nothing,
    # so a body with no Content-Length is never cut short and passed off as complete.
    captured: list[Callable[[], None]] = []

    class _Captured:
        def __init__(self, _interval: float, fire: Callable[[], None]) -> None:
            captured.append(fire)
            self.daemon = False

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            pass

    real_timer = pb.threading.Timer
    real_open = urllib.request.OpenerDirector.open

    def open_then_fire(self: Any, *args: Any, **kwargs: Any) -> Any:
        answer = real_open(self, *args, **kwargs)
        captured[-1]()
        return answer

    pb.threading.Timer = _Captured  # type: ignore[assignment,misc]
    urllib.request.OpenerDirector.open = open_then_fire  # type: ignore[method-assign]
    try:
        raced = outcome(lambda: opener(None, "fast"))
    finally:
        pb.threading.Timer = real_timer  # type: ignore[misc]
        urllib.request.OpenerDirector.open = real_open  # type: ignore[method-assign]
    check(
        cid,
        f"a watchdog that fired before the caller finished the header phase is a deadline "
        f"failure ({type(raced).__name__})",
        isinstance(raced, urllib.error.URLError) and isinstance(raced.reason, TimeoutError),
    )

    class _InFlight:
        def __init__(self, _interval: float, fire: Callable[[], None]) -> None:
            self._fire = fire
            self.daemon = False

        def start(self) -> None:
            pass

        def cancel(self) -> None:
            # The callback already passed Timer's own check: it runs after cancel() returns.
            def late() -> None:
                time.sleep(0.1)
                self._fire()

            threading.Thread(target=late, daemon=True).start()

    pb.threading.Timer = _InFlight  # type: ignore[assignment,misc]
    try:
        late_body = outcome(lambda: drain(opener(None, "nolen")))
    finally:
        pb.threading.Timer = real_timer  # type: ignore[misc]
    check(
        cid,
        f"a watchdog callback still in flight after the header phase finished cuts nothing "
        f"({len(late_body) if isinstance(late_body, bytes) else late_body!r})",
        late_body == BODY,
    )

    # A read broken after the watchdog fired is a TimeoutError; before it, the read's own error.
    class _BrokenRead:
        length = None

        def read1(self, _size: int) -> bytes:
            raise ConnectionResetError("reset")

        def close(self) -> None:
            pass

    kinds = []
    for expired in (True, False):
        meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=60.0))
        meter.expired = expired
        wrapped = pb._PlainURLResponse(_BrokenRead(), meter)  # type: ignore[arg-type]
        kinds.append(type(outcome(partial(wrapped.read, 10))).__name__)
        meter.stop()
    check(
        cid,
        f"a broken read is a TimeoutError after the watchdog, its own error before ({kinds})",
        kinds == ["TimeoutError", "ConnectionResetError"],
    )
    # A body read to its end stops its meter even when the caller never closes it.
    unclosed = opener(None, "fast", body_budget=og.BodyBudget(total_s=0.3))
    unclosed_body = unclosed.read()
    time.sleep(0.5)
    check(
        cid,
        f"a body read to its end stops its meter without a close ({unclosed._meter.expired})",
        unclosed_body == BODY and not unclosed._meter.expired,
    )
    unclosed.close()
    stopped: list[bool] = []
    with opener(None, "fast", body_budget=og.BodyBudget(total_s=0.3)) as quick:
        quick_body = quick.read()
    quick._meter._abort = lambda: stopped.append(True)
    time.sleep(0.5)
    check(
        cid,
        f"a body read in time stops its meter, which never fires later ({stopped})",
        quick_body == BODY and stopped == [] and not quick._meter.expired,
    )

    # Unit spies (fast, by assertion): a sized read stops at its size without another read and
    # leaves the meter running; close() and the context exit stop the meter and close urllib's
    # response.
    class _SpyMeter:
        expired = False

        def __init__(self) -> None:
            self.stops = 0

        def check(self, n: int) -> None:
            return None

        def stop(self) -> None:
            self.stops += 1

    class _SpyResponse:
        length = None

        def __init__(self) -> None:
            self.reads: list[int] = []
            self.closed = 0

        def read1(self, size: int) -> bytes:
            self.reads.append(size)
            return b"x" * size

        def close(self) -> None:
            self.closed += 1

    spy_meter, spy_response = _SpyMeter(), _SpyResponse()
    sized = pb._PlainURLResponse(spy_response, spy_meter)  # type: ignore[arg-type]
    sized_body = sized.read(4)
    check(
        cid,
        f"a sized read stops at its size: one read, the meter still running "
        f"({sized_body!r}, {spy_response.reads}, {spy_meter.stops})",
        sized_body == b"xxxx" and spy_response.reads == [4] and spy_meter.stops == 0,
    )
    sized.close()
    check(
        cid,
        f"close() stops the meter and closes urllib's response "
        f"({spy_meter.stops}, {spy_response.closed})",
        spy_meter.stops == 1 and spy_response.closed == 1,
    )
    spy_meter, spy_response = _SpyMeter(), _SpyResponse()
    with pb._PlainURLResponse(spy_response, spy_meter):  # type: ignore[arg-type]
        pass
    check(
        cid,
        f"leaving the context stops the meter and closes urllib's response "
        f"({spy_meter.stops}, {spy_response.closed})",
        spy_meter.stops == 1 and spy_response.closed == 1,
    )


# -- H: HTTPS ------------------------------------------------------------------------------------


def part_h() -> None:
    cid = "FTF-H012-P3-F2 H"
    with tempfile.TemporaryDirectory() as tmp:
        cert, key = Path(tmp) / "c.pem", Path(tmp) / "k.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,digitalSignature,keyCertSign",
            ],
            check=True,
            capture_output=True,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))

        class _TLS(_Server):
            def get_request(self) -> Any:
                sock, address = super().get_request()
                return context.wrap_socket(sock, server_side=True), address

        server = _TLS(("127.0.0.1", 0), _Drip)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"https://127.0.0.1:{server.server_address[1]}"

        def tls(path: str, **kwargs: Any) -> Any:
            return pb.urlopen_in_boundary(
                urllib.request.Request(f"{base}/{path}"),
                boundary=None,
                surface="source",
                timeout=5.0,
                **kwargs,
            )

        saved = os.environ.get("SSL_CERT_FILE")
        os.environ["SSL_CERT_FILE"] = str(cert)
        try:
            got, took = timed(partial(tls, "hdrip", deadline=0.5))
            whole = outcome(lambda: drain(tls("fast")))
            real_gai = socket.getaddrinfo

            def slow_gai(*args: Any, **kwargs: Any) -> Any:
                time.sleep(0.8)
                return real_gai(*args, **kwargs)

            socket.getaddrinfo = slow_gai
            try:
                slow_got, slow_took = timed(partial(tls, "hdrip", deadline=0.5))
            finally:
                socket.getaddrinfo = real_gai
        finally:
            if saved is None:
                os.environ.pop("SSL_CERT_FILE", None)
            else:
                os.environ["SSL_CERT_FILE"] = saved
        check(
            cid,
            f"HTTPS: a header drip is cut at the deadline ({type(got).__name__}, {took:.2f} s)",
            isinstance(got, urllib.error.URLError)
            and isinstance(got.reason, TimeoutError)
            and took < 2.0,
        )
        check(
            cid,
            f"HTTPS: a deadline spent during a slow lookup ends the call once the socket exists "
            f"({type(slow_got).__name__}, {slow_took:.2f} s)",
            isinstance(slow_got, urllib.error.URLError)
            and isinstance(slow_got.reason, TimeoutError)
            and slow_took < 2.0,
        )
        size = len(whole) if isinstance(whole, bytes) else whole
        check(cid, f"HTTPS: a whole body over a trusted certificate ({size!r})", whole == BODY)
        untrusted = outcome(lambda: tls("fast"))
        check(
            cid,
            f"HTTPS: a certificate the default trust store does not know is refused "
            f"({type(untrusted).__name__}: {getattr(untrusted, 'reason', untrusted)!r:.80})",
            isinstance(untrusted, urllib.error.URLError)
            and isinstance(untrusted.reason, ssl.SSLCertVerificationError),
        )
        server.shutdown()


# -- C: the callers -------------------------------------------------------------------------------

PLAIN_CALLERS = (
    "apps/api/app/auth/oidc_login.py",
    "apps/api/app/services/storage_semantics_client.py",
    "packages/litellm_client/secret_manager_integration.py",
    "workers/training/object_store_probe.py",
)


def part_c() -> None:
    cid = "FTF-H012-P3-F2 C"
    found: dict[str, list[str]] = {}
    for root in ("apps/api/app", "packages", "workers"):
        for path in sorted((ROOT / root).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel == "packages/security/privacy_boundary.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "urlopen_in_boundary"
                ):
                    found.setdefault(rel, []).extend(
                        ast.unparse(k.value) for k in node.keywords if k.arg == "deadline"
                    )
    check(
        cid,
        f"the callers that reach the plain path are exactly the listed four ({sorted(found)})",
        sorted(found) == sorted(PLAIN_CALLERS),
    )
    check(
        cid,
        f"no caller passes a None deadline ({found})",
        all(value != "None" for values in found.values() for value in values),
    )


def main() -> int:
    part_a()
    part_n()
    part_h()
    part_c()
    if FAILURES:
        print(f"FTF-H012-P3-F2: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H012-P3-F2 task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
