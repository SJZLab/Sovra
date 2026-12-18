#!/usr/bin/env python3
# ruff: noqa: E501 -- check labels carry the measured outcome on one line
"""FTF-H012-P3-F1 -- no source read, and no guarded call, is unbounded in time.

The certifier's finding (FTF-H012-P3, BLOCKING 1): `timeout` bounds one socket operation only, so
a server that drips one byte per interval held a source read -- and the API thread running it --
open without limit. This proof runs every bound against a REAL local server that drips:

  G  the guard (packages/security/outbound_guard.py): a header phase dripped past `deadline` is
     an `OutboundGuardError` of that exact type marked `deadline_expired`, for the buffered and
     the streamed fetch; a body past its total, and a
     streamed body under its rate floor, are `BodyTooSlowError`; an honest fast body with a floor
     is read whole; `None`, NaN, 0, a negative or a bool deadline and a malformed `BodyBudget` are
     refused before any socket; a non-stream fetch refuses a rate floor.
  B  the same through the private boundary (packages/security/privacy_boundary.py):
     `guarded_fetch_in_boundary`, `guarded_stream_fetch_in_boundary`, `open_boundary_stream`,
     `boundary_fetch` and `urlopen_in_boundary`.
  S  the dataset source transport (FTF-H012 P1's S3 windows and P3's REST pages): a dripped
     header or body, a body under SOURCE_MIN_RATE_BPS, and a spent step budget are the
     transient `source_too_slow` -- the last with no socket at all.
  R  a REST page (P3) dripped through the real guard is `source_too_slow`.
  E  the step itself: past half its budget a step ends after the part it stored; a blocked step
     that stored nothing adds to `stalled_steps`, one that stored something resets it.
  X  the callers whose defaults would be wrong: the gateway's streamed completion has a 600 s
     total and no rate floor; the Factory's object store streams with a 1 MiB/s floor and an
     upload deadline grown by the request body; a large artifact is read with a total sized
     from its expected size.
  P  PostgreSQL (P2): every connection carries the keepalive and tcp_user_timeout settings; the
     watchdog shuts a blocked socket down and turns the driver error into `source_too_slow`; a
     spent step budget stops before the next page. (A real blocked query is in the P2
     integration proof, against PostgreSQL itself.)

Run directly: python3 tests/tasks/test_ftf_h012_p3_f1.py
"""

from __future__ import annotations

import dataclasses
import ipaddress
import json
import math
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (ROOT, ROOT / "apps/api"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import psycopg  # noqa: E402
from packages.security import outbound_guard as og  # noqa: E402
from packages.security import privacy_boundary as pb  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

from app.datasets import dataset_source_ingestion_store as store  # noqa: E402
from app.datasets import source_ingestion as si  # noqa: E402
from app.datasets import source_postgres as pg  # noqa: E402
from app.datasets import source_rest as rest  # noqa: E402
from app.datasets import source_s3 as s3  # noqa: E402

FAILURES: list[str] = []
# scripts/mutation_gate.py sets this only while a mutant runs: stop at the first failed check.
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


# -- a real server that drips ------------------------------------------------------------------

BODY = b"x" * 200_000
PAGE = b'{"items": [{"id": 1}, {"id": 2}], "next": null}'


class _Drip(socketserver.BaseRequestHandler):
    """Answers by path. /hdrip: the status line and headers one byte per 50 ms. /bdrip: headers
    at once, then the body one byte per 100 ms. /cdrip: the same with no Content-Length (the body
    ends when the connection closes, so a cut body reads as a clean end). /reset: a reset with no answer. /short: 100 bytes of the
    declared body, then a close. /slow: 10 bytes per 100 ms (100 B/s). /fast: a
    200 kB body at once. /rest/*: the same, as a REST page with its version header."""

    def handle(self) -> None:
        SERVER_STATS["connections"] += 1
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            data += chunk
        head_end = data.index(b"\r\n\r\n") + 4
        sent_length = 0
        for line in data[:head_end].split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                sent_length = int(line.split(b":", 1)[1])
        # Read a request body whole before answering, so a large upload is not reset.
        while len(data) - head_end < sent_length:
            chunk = self.request.recv(65536)
            if not chunk:
                return
            data += chunk
        path = data.split(b" ", 2)[1].decode().split("?")[0]
        page = path.startswith("/rest/")
        body = PAGE if page else BODY
        extra = b"X-Snapshot-Id: v1\r\nContent-Type: application/json\r\n" if page else b""
        head = (
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n"
            + extra
            + b"Connection: close\r\n\r\n"
        )
        mode = path.rsplit("/", 1)[-1]
        if mode == "cdrip":
            head = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n"
            mode = "bdrip"
        try:
            if mode == "hdrip":
                for byte in head:
                    self.request.sendall(bytes([byte]))
                    time.sleep(0.05)
                self.request.sendall(body)
            elif mode == "bdrip":
                self.request.sendall(head)
                for byte in body:
                    self.request.sendall(bytes([byte]))
                    time.sleep(0.1)
            elif mode == "rstbody":
                self.request.sendall(head + body[:1000])
                time.sleep(0.1)
                # An abortive close (linger on, 0 s): the peer sees a reset mid-body.
                self.request.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, (1).to_bytes(4, "little") + bytes(4)
                )
                # Closed here, so no orderly shutdown (FIN) goes out first.
                self.request.close()
                return
            elif mode == "loc200":
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nLocation: /fast\r\n"
                    b"Connection: close\r\n\r\nhere"
                )
            elif mode in ("r1", "r2"):
                target = b"/fast" if mode == "r1" else b"/r1"
                self.request.sendall(
                    b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: "
                    + target
                    + b"\r\nConnection: close\r\n\r\n"
                )
            elif mode == "garbage":
                self.request.sendall(b"NOT HTTP AT ALL\r\n\r\n")
            elif mode == "big":
                huge = b"y" * (2 * 1024 * 1024)
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(huge)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + huge
                )
            elif mode == "stall":
                self.request.sendall(head + body[:1])
                time.sleep(30.0)
            elif mode == "nolen":
                self.request.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + body)
            elif mode == "pause":
                self.request.sendall(head)
                time.sleep(1.0)
                self.request.sendall(body)
            elif mode == "reset":
                self.request.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, (1).to_bytes(4, "little") * 2
                )
                return
            elif mode == "short":
                self.request.sendall(head + body[:100])
            elif mode == "slow":
                self.request.sendall(head)
                for at in range(0, len(body), 10):
                    self.request.sendall(body[at : at + 10])
                    time.sleep(0.1)
            else:
                self.request.sendall(head + body)
        except OSError:
            return


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


SERVER_STATS = {"connections": 0}
SERVER = _Server(("127.0.0.1", 0), _Drip)
PORT = SERVER.server_address[1]
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{PORT}"
POLICY = ConnectionPolicy(
    name="p3f1",
    allowed_schemes=frozenset({"http"}),
    allowed_ports=frozenset({PORT}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
)


def _header_deadline(got: object) -> bool:
    """The header phase past its deadline: the exact OutboundGuardError type (FTF-R006-P1a-11
    pins it), marked deadline_expired."""
    return type(got) is og.OutboundGuardError and got.deadline_expired is True


class Hung(Exception):
    """A call still running at timed()'s limit: a bound that did not hold."""


def timed(call: Callable[[], Any], limit: float = 45.0) -> tuple[Any, float]:
    """(outcome, seconds). The call runs in a daemon thread, so a bound that fails makes the
    check RED at `limit` instead of hanging the proof."""
    box: list[Any] = []
    started = time.monotonic()
    worker = threading.Thread(target=lambda: box.append(outcome(call)), daemon=True)
    worker.start()
    worker.join(limit)
    took = time.monotonic() - started
    return (box[0] if box else Hung(f"still running after {limit:g} s")), took


def drain(stream: Any) -> bytes:
    read = getattr(stream, "read_chunk", None) or stream.read
    out = b""
    with stream:
        while True:
            data = read(4096)
            if not data:
                return out
            out += data


# -- G: the guard ------------------------------------------------------------------------------


class _SpyMeter:
    """Stands in for a BodyMeter: counts stop() and records what each read was checked with."""

    expired = False

    def __init__(self) -> None:
        self.checked: list[int] = []
        self.stops = 0

    def check(self, n: int) -> None:
        self.checked.append(n)

    def stop(self) -> None:
        self.stops += 1


class _Chunks:
    """An in-memory body: each read1 returns the next chunk."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = list(chunks)

    def read1(self, _size: int = -1) -> bytes:
        return self._chunks.pop(0)


def unit_g() -> None:
    """No network, no timer: the end-of-body bookkeeping of the guard, by assertion."""
    cid = "FTF-H012-P3-F1 G"
    aborts: list[str] = []
    finished = og.BodyMeter(lambda: aborts.append("abort"), og.BodyBudget(total_s=600.0))
    finished.stop()
    finished._expire()
    check(
        cid,
        f"a late timer never cuts a finished body (expired={finished.expired}, aborts={aborts})",
        finished.expired is False and aborts == [],
    )
    spy = _SpyMeter()
    stream = og.GuardedStreamResponse(
        status=200,
        headers={},
        final_url="http://unit.invalid/",
        _connection=cast(Any, None),
        _response=cast(Any, _Chunks(b"ab", b"")),
        _meter=cast(Any, spy),
    )
    reads = [(stream.read_chunk(), spy.stops), (stream.read_chunk(), spy.stops)]
    check(
        cid,
        f"read_chunk stops the meter at the end of the body, not after data ({reads}, {spy.checked})",
        reads == [(b"ab", 0), (b"", 1)] and spy.checked == [2, 0],
    )


def unit_b() -> None:
    """No network, no timer: BoundaryStream stops its meter at the end of the body only."""
    cid = "FTF-H012-P3-F1 B"
    spy = _SpyMeter()
    stream = object.__new__(pb.BoundaryStream)
    stream._meter = cast(Any, spy)
    reads = [(stream._metered(b"x"), spy.stops), (stream._metered(b""), spy.stops)]
    check(
        cid,
        f"_metered stops the meter at the end of the body, not after data ({reads}, {spy.checked})",
        reads == [(b"x", 0), (b"", 1)] and spy.checked == [1, 0],
    )


def part_g() -> None:
    unit_g()
    cid = "FTF-H012-P3-F1 G"
    got, took = timed(
        lambda: og.guarded_stream_fetch(f"{BASE}/hdrip", POLICY, method="GET", deadline=0.5)
    )
    check(
        cid,
        f"a streamed fetch whose headers drip is a marked OutboundGuardError near its deadline "
        f"({type(got).__name__}, {took:.2f} s)",
        _header_deadline(got) and took < 2.0,
    )
    got, took = timed(lambda: og.guarded_fetch(f"{BASE}/hdrip", POLICY, deadline=0.5))
    check(
        cid,
        f"a buffered fetch whose headers drip is a marked OutboundGuardError near its deadline "
        f"({type(got).__name__}, {took:.2f} s)",
        _header_deadline(got) and took < 2.0,
    )
    got, took = timed(
        lambda: drain(
            og.guarded_stream_fetch(
                f"{BASE}/bdrip", POLICY, method="GET", body_budget=og.BodyBudget(total_s=0.5)
            )
        )
    )
    check(
        cid,
        f"a streamed body past its total is BodyTooSlowError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, og.BodyTooSlowError) and took < 2.0,
    )
    got, took = timed(
        lambda: og.guarded_fetch(f"{BASE}/bdrip", POLICY, body_budget=og.BodyBudget(total_s=0.5))
    )
    check(
        cid,
        f"a buffered body past its total is BodyTooSlowError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, og.BodyTooSlowError) and took < 2.0,
    )
    # A close-delimited body cut by the watchdog ends like a complete one; the meter's mark,
    # not the read, is what makes it a failure.
    got, took = timed(
        lambda: og.guarded_fetch(f"{BASE}/cdrip", POLICY, body_budget=og.BodyBudget(total_s=0.5))
    )
    check(
        cid,
        f"a buffered close-delimited body past its total is BodyTooSlowError, never a short body "
        f"({type(got).__name__}, {took:.2f} s)",
        isinstance(got, og.BodyTooSlowError) and took < 2.0,
    )
    not_budget = outcome(lambda: og.BodyMeter(lambda: None, (60.0, None, 20.0)))  # type: ignore[arg-type]
    check(
        cid,
        f"a meter refuses anything but a BodyBudget ({type(not_budget).__name__})",
        type(not_budget) is og.OutboundGuardError,
    )
    # The watchdog's mark alone refuses the next read (the clock is held back so only the
    # mark can be what refuses it).
    fired_meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=0.05))
    deadline_at = time.monotonic() + 2.0
    while not fired_meter.expired and time.monotonic() < deadline_at:
        time.sleep(0.01)
    held = og.time.monotonic
    og.time.monotonic = lambda: held() - 1000.0
    try:
        got = outcome(lambda: fired_meter.check(1))
    finally:
        og.time.monotonic = held
    check(
        cid,
        f"after the watchdog fired, the next read is BodyTooSlowError ({type(got).__name__})",
        fired_meter.expired and isinstance(got, og.BodyTooSlowError),
    )
    # The total is inclusive: a read exactly at it is refused.
    fake = [1000.0]
    saved_monotonic = og.time.monotonic
    og.time.monotonic = lambda: fake[0]
    try:
        edge = og.BodyMeter(lambda: None, og.BodyBudget(total_s=60.0))
        fake[0] = 1060.0
        got = outcome(lambda: edge.check(1))
    finally:
        og.time.monotonic = saved_monotonic
        edge.stop()
    check(
        cid,
        f"a read exactly at the total is BodyTooSlowError ({type(got).__name__})",
        isinstance(got, og.BodyTooSlowError),
    )
    # The end of a body (a read of 0 bytes) is never judged by the rate floor.
    fake = [1000.0]
    og.time.monotonic = lambda: fake[0]
    try:
        ending = og.BodyMeter(
            lambda: None, og.BodyBudget(total_s=60.0, min_rate_bps=1000, window_s=1.0)
        )
        fake[0] = 1000.5
        ending.check(10_000)
        fake[0] = 1003.0
        got = outcome(lambda: ending.check(0))
    finally:
        og.time.monotonic = saved_monotonic
        ending.stop()
    check(
        cid,
        f"the end of a body after a pause is not under the floor ({got!r})",
        got is None,
    )
    # The window is exactly the last window_s: a sample at its start leaves it.
    fake = [1000.0]
    og.time.monotonic = lambda: fake[0]
    try:
        windowed = og.BodyMeter(
            lambda: None, og.BodyBudget(total_s=60.0, min_rate_bps=1000, window_s=1.0)
        )
        fake[0] = 1000.5
        windowed.check(600)
        fake[0] = 1001.5
        got = outcome(lambda: windowed.check(600))
    finally:
        og.time.monotonic = saved_monotonic
        windowed.stop()
    check(
        cid,
        f"600 bytes in the last 1 s window is under a 1000 B/s floor ({type(got).__name__})",
        isinstance(got, og.BodyTooSlowError),
    )
    # The floor is a rate over the whole window: 1500 bytes in a 2 s window is under 1000 B/s
    # (a floor read as "bytes per window" would pass it).
    fake = [1000.0]
    og.time.monotonic = lambda: fake[0]
    try:
        two_s = og.BodyMeter(
            lambda: None, og.BodyBudget(total_s=60.0, min_rate_bps=1000, window_s=2.0)
        )
        fake[0] = 1002.0
        got = outcome(lambda: two_s.check(1500))
    finally:
        og.time.monotonic = saved_monotonic
        two_s.stop()
    check(
        cid,
        f"1500 bytes over a 2 s window is under a 1000 B/s floor ({type(got).__name__})",
        isinstance(got, og.BodyTooSlowError),
    )
    # The floor is judged from the first full window on, inclusive.
    fake = [1000.0]
    og.time.monotonic = lambda: fake[0]
    try:
        first = og.BodyMeter(
            lambda: None, og.BodyBudget(total_s=60.0, min_rate_bps=1000, window_s=1.0)
        )
        fake[0] = 1001.0
        got = outcome(lambda: first.check(500))
    finally:
        og.time.monotonic = saved_monotonic
        first.stop()
    check(
        cid,
        f"500 bytes over exactly the first 1 s window is under a 1000 B/s floor ({type(got).__name__})",
        isinstance(got, og.BodyTooSlowError),
    )
    # A stopped meter (the body ended in time) never aborts later.
    late: list[bool] = []
    stopped = og.BodyMeter(lambda: late.append(True), og.BodyBudget(total_s=0.2))
    stopped.stop()
    time.sleep(0.4)
    check(
        cid,
        f"a meter stopped before its total never fires ({late}, expired={stopped.expired})",
        late == [] and not stopped.expired,
    )

    # A read the watchdog broke with a socket error is BodyTooSlowError, never a raw OSError;
    # the same error before the budget stays the socket's own failure.
    class _Broken:
        def read1(self, _size: int) -> bytes:
            raise ConnectionResetError("reset by the watchdog's shutdown")

    for expire, want in ((True, og.BodyTooSlowError), (False, ConnectionResetError)):
        broken_meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=60.0))
        if expire:
            broken_meter.expired = True
        streamed = og.GuardedStreamResponse(
            status=200,
            headers={},
            final_url="x",
            _connection=None,  # type: ignore[arg-type]
            _response=_Broken(),  # type: ignore[arg-type]
            _meter=broken_meter,
        )
        got = outcome(partial(streamed.read_chunk, 10))
        broken_meter.stop()
        check(
            cid,
            f"a socket error on a stream read {'after' if expire else 'before'} the watchdog "
            f"fired is {want.__name__} ({type(got).__name__})",
            type(got) is want,
        )
    # close() stops the meter and releases the connection once, however often it is called.
    closes: list[str] = []

    class _Conn:
        def close(self) -> None:
            closes.append("conn")

    closing_meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=0.2))
    twice = og.GuardedStreamResponse(
        status=200,
        headers={},
        final_url="x",
        _connection=_Conn(),  # type: ignore[arg-type]
        _response=None,  # type: ignore[arg-type]
        _meter=closing_meter,
    )
    twice.close()
    twice.close()
    time.sleep(0.3)
    check(
        cid,
        f"a stream closed twice releases its connection once and its meter never fires "
        f"({closes}, expired={closing_meter.expired})",
        closes == ["conn"] and not closing_meter.expired and twice.read_chunk(10) == b"",
    )
    # The header deadline does not shorten the body's reads: after the headers, each read
    # waits up to the caller's own timeout again (here a 1 s pause under a 0.6 s deadline).
    got = outcome(
        lambda: drain(
            og.guarded_stream_fetch(
                f"{BASE}/pause", POLICY, method="GET", timeout=3.0, deadline=0.6
            )
        )
    )
    check(
        cid,
        f"a body that pauses past the header deadline but within the read timeout is read "
        f"whole ({type(got).__name__})",
        got == BODY,
    )
    got = outcome(lambda: og.guarded_fetch(f"{BASE}/pause", POLICY, timeout=3.0, deadline=0.6).body)
    check(
        cid,
        f"a buffered body that pauses past the header deadline but within the read timeout "
        f"is read whole ({type(got).__name__})",
        got == BODY,
    )
    # A deadline spent before the first socket (here by the address check alone) is a plain
    # failed call: no request is sent.
    for spent_name, spent_call in (
        ("guarded_fetch", partial(og.guarded_fetch, f"{BASE}/fast", POLICY, deadline=1e-9)),
        (
            "guarded_stream_fetch",
            partial(og.guarded_stream_fetch, f"{BASE}/fast", POLICY, method="GET", deadline=1e-9),
        ),
    ):
        before_spent = SERVER_STATS["connections"]
        got = outcome(spent_call)
        check(
            cid,
            f"{spent_name}: a deadline spent before any socket is an OutboundGuardError with no "
            f"request sent ({type(got).__name__})",
            type(got) is og.OutboundGuardError
            and "exceeded the call deadline" in str(got)
            and SERVER_STATS["connections"] == before_spent,
        )
    # A body cut by the peer (not by the budget) is the plain connection failure.
    got = outcome(lambda: og.guarded_fetch(f"{BASE}/rstbody", POLICY))
    check(
        cid,
        f"a buffered body the peer resets is a plain connection failure, not too slow "
        f"({type(got).__name__}: {got})",
        type(got) is og.OutboundGuardError and "failed" in str(got) and not got.deadline_expired,
    )
    # Only a redirect status is followed: a 200 that carries a Location is the answer itself.
    following = dataclasses.replace(POLICY, allow_redirects=True)
    got = outcome(lambda: og.guarded_fetch(f"{BASE}/loc200", following).body)
    check(cid, f"a 200 with a Location header is not followed ({str(got)[:20]!r})", got == b"here")
    one_hop = dataclasses.replace(POLICY, allow_redirects=True, max_redirects=1)
    hop = outcome(lambda: og.guarded_fetch(f"{BASE}/r1", one_hop).body)
    hops = outcome(lambda: og.guarded_fetch(f"{BASE}/r2", one_hop))
    check(
        cid,
        f"max_redirects=1 follows one redirect and refuses the second "
        f"({type(hop).__name__}, {type(hops).__name__})",
        hop == BODY and type(hops).__name__ == "OutboundPolicyError",
    )
    # The final URL is the one answered: the request's own, unless a redirect was followed.
    plain_fetch = outcome(lambda: og.guarded_fetch(f"{BASE}/fast", POLICY))
    unfollowed = outcome(
        lambda: og.guarded_fetch(f"{BASE}/r1", dataclasses.replace(POLICY, allow_redirects=False))
    )
    followed = outcome(
        lambda: og.guarded_fetch(
            f"{BASE}/r1", dataclasses.replace(POLICY, allow_redirects=True, max_redirects=1)
        )
    )
    check(
        cid,
        f"final_url: the request's own, or the followed target "
        f"({[getattr(r, 'final_url', r) for r in (plain_fetch, unfollowed, followed)]})",
        getattr(plain_fetch, "final_url", None) == f"{BASE}/fast"
        and getattr(unfollowed, "final_url", None) == f"{BASE}/r1"
        and getattr(unfollowed, "status", None) == 302
        and getattr(followed, "final_url", None) == f"{BASE}/fast",
    )
    # A malformed answer inside the deadline is the parser's own HTTPException, as before.
    got = outcome(lambda: og.guarded_fetch(f"{BASE}/garbage", POLICY))
    check(
        cid,
        f"a malformed status line is the parser's HTTPException, not a wrapped failure "
        f"({type(got).__name__})",
        isinstance(got, og.HTTPException) and not isinstance(got, og.OutboundGuardError),
    )
    # A read the meter cut that still returns quietly (as some Python versions do after the
    # socket is shut down) is a deadline, never a complete body.
    real_capped = og.read_capped

    def quiet_after_budget(*_a: Any, **_k: Any) -> bytes:
        time.sleep(0.5)
        return b"partial"

    og.read_capped = quiet_after_budget
    try:
        quiet = outcome(
            lambda: og.guarded_fetch(f"{BASE}/fast", POLICY, body_budget=og.BodyBudget(total_s=0.2))
        )
    finally:
        og.read_capped = real_capped
    check(
        cid,
        f"a buffered read that returns quietly after the budget is spent is BodyTooSlowError "
        f"({type(quiet).__name__})",
        isinstance(quiet, og.BodyTooSlowError),
    )
    # The read-side total: a read after the total is refused even when the watchdog has not
    # run yet (a 60 s timer cannot be what fires here; the clock is moved past it).
    aborted: list[bool] = []
    meter = og.BodyMeter(lambda: aborted.append(True), og.BodyBudget(total_s=60.0))
    real_monotonic = og.time.monotonic
    og.time.monotonic = lambda: real_monotonic() + 61.0
    try:
        got = outcome(lambda: meter.check(1))
    finally:
        og.time.monotonic = real_monotonic
        meter.stop()
    check(
        cid,
        f"a read after the total is BodyTooSlowError and aborts, before the watchdog runs "
        f"({type(got).__name__}, {aborted})",
        isinstance(got, og.BodyTooSlowError) and aborted == [True],
    )
    floor = og.BodyBudget(total_s=30.0, min_rate_bps=1000, window_s=0.5)
    got, took = timed(
        lambda: drain(
            og.guarded_stream_fetch(f"{BASE}/slow", POLICY, method="GET", body_budget=floor)
        )
    )
    check(
        cid,
        f"a streamed body under its rate floor is BodyTooSlowError long before its total "
        f"({type(got).__name__}, {took:.2f} s)",
        isinstance(got, og.BodyTooSlowError) and took < 3.0,
    )
    got = outcome(
        lambda: drain(
            og.guarded_stream_fetch(f"{BASE}/fast", POLICY, method="GET", body_budget=floor)
        )
    )
    check(cid, "an honest fast body with a floor is read whole", got == BODY)
    got = outcome(lambda: og.guarded_fetch(f"{BASE}/fast", POLICY))
    check(
        cid,
        "a buffered fetch within its defaults is read whole",
        getattr(got, "body", None) == BODY,
    )
    before = SERVER_STATS["connections"]
    for bad in (None, math.nan, math.inf, 0, -1.0, True, "5"):
        for name, call in (
            ("guarded_fetch", lambda b=bad: og.guarded_fetch(f"{BASE}/fast", POLICY, deadline=b)),
            (
                "guarded_stream_fetch",
                lambda b=bad: og.guarded_stream_fetch(f"{BASE}/fast", POLICY, deadline=b),
            ),
        ):
            got = outcome(call)
            check(
                cid,
                f"{name} refuses deadline={bad!r} before any socket ({type(got).__name__})",
                type(got) is og.OutboundGuardError,
            )
    for label, make in (
        ("total_s=None", lambda: og.BodyBudget(total_s=None)),  # type: ignore[arg-type]
        ("total_s=inf", lambda: og.BodyBudget(total_s=math.inf)),
        ("total_s=0", lambda: og.BodyBudget(total_s=0)),
        ("window_s=0", lambda: og.BodyBudget(window_s=0)),
        ("min_rate_bps=0", lambda: og.BodyBudget(min_rate_bps=0)),
        ("min_rate_bps=1.5", lambda: og.BodyBudget(min_rate_bps=1.5)),  # type: ignore[arg-type]
        ("min_rate_bps=True", lambda: og.BodyBudget(min_rate_bps=True)),
    ):
        check(cid, f"BodyBudget refuses {label}", isinstance(outcome(make), og.OutboundGuardError))
    got = outcome(
        lambda: og.guarded_fetch(
            f"{BASE}/fast", POLICY, body_budget=og.BodyBudget(total_s=5.0, min_rate_bps=10)
        )
    )
    check(
        cid,
        "a buffered fetch refuses a rate floor (its body is one read)",
        type(got) is og.OutboundGuardError,
    )
    got = outcome(lambda: og.guarded_fetch(f"{BASE}/fast", POLICY, body_budget=5.0))  # type: ignore[arg-type]
    check(
        cid, "a body budget that is not a BodyBudget is refused", type(got) is og.OutboundGuardError
    )
    check(
        cid,
        f"no refused call opened a connection ({SERVER_STATS['connections'] - before})",
        SERVER_STATS["connections"] == before,
    )
    check(
        cid,
        "the defaults are finite: 60 s headers, 60 s buffered body, 300 s streamed body",
        (og.HEADER_DEADLINE_S, og.FETCH_BODY.total_s, og.STREAM_BODY.total_s) == (60.0, 60.0, 300.0)
        and og.STREAM_BODY.min_rate_bps is None,
    )


# -- B: the private boundary -------------------------------------------------------------------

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
            "boundary_id": "p3-f1",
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


class _Installed:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


PROFILES: dict[str, Any] = {"organization_profile": "zero_egress", "project_profile": "zero_egress"}


def part_b() -> None:
    unit_b()
    cid = "FTF-H012-P3-F1 B"
    declared = _boundary()
    # A budget spent exactly at the connect step (remaining == 0) builds no connection. The
    # clock is moved only for _open's own two readings: its start, then the deadline later.
    real_clock = pb.time.monotonic
    opened: list[float] = []

    def open_clock() -> float:
        if sys._getframe(1).f_code.co_name != "_open":
            return real_clock()
        opened.append(1000.0 if not opened else 1000.5)
        return opened[-1]

    built: list[str] = []
    real_build = pb._build_connection

    def build(*a: Any, **k: Any) -> Any:
        built.append("conn")
        return real_build(*a, **k)

    pb.time.monotonic = open_clock
    pb._build_connection = build
    try:
        got = outcome(
            lambda: pb.boundary_fetch(declared, "source", f"{BASE}/fast", deadline=0.5, **PROFILES)
        )
    finally:
        pb.time.monotonic = real_clock
        pb._build_connection = real_build
    check(
        cid,
        f"a deadline spent exactly at the connect step builds no connection "
        f"({type(got).__name__}, {built})",
        isinstance(got, pb.BoundaryTransportError) and built == [] and len(opened) == 2,
    )
    # A whole body is returned whole; a body cut short of its Content-Length is a failure.
    whole = outcome(lambda: pb.boundary_fetch(declared, "source", f"{BASE}/fast", **PROFILES))
    cut = outcome(lambda: pb.boundary_fetch(declared, "source", f"{BASE}/short", **PROFILES))
    check(
        cid,
        f"boundary_fetch returns a complete body and refuses a truncated one "
        f"({type(whole).__name__}, {type(cut).__name__})",
        getattr(whole, "body", None) == BODY
        and getattr(whole, "status", None) == 200
        and type(cut) is pb.BoundaryTransportError,
    )
    # The request body bound: bytes up to _MAX_BODY_BYTES go out; anything else is refused
    # before any socket.
    before_body = SERVER_STATS["connections"]
    bodies = [
        outcome(
            partial(
                pb.boundary_fetch,
                declared,
                "source",
                f"{BASE}/fast",
                method="POST",
                body=sent,
                **PROFILES,
            )
        )
        for sent in cast(tuple[Any, ...], ("text", b"x" * (pb._MAX_BODY_BYTES + 1)))
    ]
    refused_before_socket = SERVER_STATS["connections"] == before_body
    at_bound = outcome(
        partial(
            pb.boundary_fetch,
            declared,
            "source",
            f"{BASE}/fast",
            method="POST",
            body=b"x" * pb._MAX_BODY_BYTES,
            **PROFILES,
        )
    )
    check(
        cid,
        f"boundary_fetch sends a body of exactly the bound and refuses a str or a larger one "
        f"before any socket ({[type(b).__name__ for b in bodies]}, {type(at_bound).__name__})",
        all(type(b) is pb.InvalidBoundaryRequestError for b in bodies)
        and refused_before_socket
        and getattr(at_bound, "status", None) == 200,
    )

    # Reads that each fill their request exactly stay metered to the end.
    def one_byte_reads() -> int:
        with pb.open_boundary_stream(
            declared, "source", f"{BASE}/bdrip", body_budget=og.BodyBudget(total_s=0.5), **PROFILES
        ) as exact:
            n = 0
            while exact.read(1):
                n += 1
            return n

    got, took = timed(one_byte_reads)
    check(
        cid,
        f"open_boundary_stream: one-byte reads past the total are BoundaryDeadlineError "
        f"({type(got).__name__}, {took:.2f} s)",
        isinstance(got, pb.BoundaryDeadlineError) and took < 2.0,
    )

    # The in-boundary guarded stream classifies a broken read by the meter: after the
    # watchdog fired it is BodyTooSlowError; before, the read's own failure.
    class _Raising:
        length = None

        def __init__(self, exc: BaseException) -> None:
            self.exc = exc

        def read1(self, _size: int) -> bytes:
            raise self.exc

    class _FakeStream:
        def __init__(self, exc: BaseException, expired: bool) -> None:
            self._conn = None
            self.status = 200
            self.headers: dict[str, str] = {}
            self._response = _Raising(exc)
            self._meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=60.0))
            self._meter.expired = expired

    seen_kinds = []
    for exc, expired in (
        (ConnectionResetError("x"), True),
        (og.IncompleteRead(b""), True),
        (ConnectionResetError("x"), False),
        (og.IncompleteRead(b""), False),
    ):
        fake_stream = _FakeStream(exc, expired)
        got = outcome(partial(pb.BoundaryGuardedStream(fake_stream, "x").read_chunk, 10))  # type: ignore[arg-type]
        fake_stream._meter.stop()
        seen_kinds.append(type(got).__name__)
    check(
        cid,
        f"in-boundary guarded stream: a broken read is BodyTooSlowError after the watchdog, "
        f"else its own failure ({seen_kinds})",
        seen_kinds
        == ["BodyTooSlowError", "BodyTooSlowError", "ConnectionResetError", "StreamCutError"],
    )
    oversized = outcome(lambda: pb.boundary_fetch(declared, "source", f"{BASE}/big", **PROFILES))
    check(
        cid,
        f"boundary_fetch refuses an answer over its size bound ({type(oversized).__name__}: {oversized})",
        type(oversized) is pb.BoundaryTransportError and "size bound" in str(oversized),
    )
    before_method = SERVER_STATS["connections"]
    methods = [
        type(
            outcome(
                partial(pb.boundary_fetch, declared, "source", f"{BASE}/fast", method=m, **PROFILES)
            )
        ).__name__
        for m in cast(tuple[Any, ...], ("DELETE", "get", None))
    ]
    check(
        cid,
        f"boundary_fetch refuses a method it does not permit before any socket ({methods})",
        methods == ["InvalidBoundaryRequestError"] * 3
        and SERVER_STATS["connections"] == before_method,
    )
    raw_telemetry = outcome(
        lambda: pb.boundary_fetch(declared, "telemetry", f"{BASE}/fast", **PROFILES)
    )
    check(
        cid,
        f"boundary_fetch never sends a raw body to the telemetry surface ({type(raw_telemetry).__name__})",
        type(raw_telemetry) is pb.RawTelemetryRefusedError,
    )
    with pb.open_boundary_stream(declared, "source", f"{BASE}/fast", **PROFILES) as sized:
        first = sized.read(10)
    check(cid, f"a sized read returns exactly its size ({len(first)})", first == BODY[:10])

    def whole_read() -> bytes:
        with pb.open_boundary_stream(declared, "source", f"{BASE}/nolen", **PROFILES) as nolen:
            return bytes(nolen.read())

    unsized = outcome(whole_read)
    check(
        cid,
        f"a whole read of a body with no Content-Length is read to its end "
        f"({len(unsized) if isinstance(unsized, bytes) else unsized!r})",
        unsized == BODY,
    )
    # The header deadline does not shorten the body's reads in the boundary either.
    paused_stream = outcome(
        lambda: drain(
            pb.open_boundary_stream(
                declared, "source", f"{BASE}/pause", timeout=3.0, deadline=0.6, **PROFILES
            )
        )
    )
    paused_fetch = outcome(
        lambda: (
            pb.boundary_fetch(
                declared, "source", f"{BASE}/pause", timeout=3.0, deadline=0.6, **PROFILES
            ).body
        )
    )
    check(
        cid,
        f"in-boundary bodies that pause past the header deadline but within the read timeout "
        f"are read whole ({type(paused_stream).__name__}, {type(paused_fetch).__name__})",
        paused_stream == BODY and paused_fetch == BODY,
    )
    # boundary_fetch: a sized or a close-delimited body past its total is a deadline.
    for dripped in ("bdrip", "cdrip"):
        got, took = timed(
            partial(
                pb.boundary_fetch,
                declared,
                "source",
                f"{BASE}/{dripped}",
                body_budget=og.BodyBudget(total_s=0.5),
                **PROFILES,
            )
        )
        check(
            cid,
            f"boundary_fetch: a {dripped} body past its total is BoundaryDeadlineError "
            f"({type(got).__name__}, {took:.2f} s)",
            type(got) is pb.BoundaryDeadlineError and took < 2.0,
        )

    # A stand-in response with no read1 (its body in memory) is read with read.
    class _NoRead1:
        length = 5

        def __init__(self) -> None:
            self._left = b"hello"

        def read(self, amt: int | None = None) -> bytes:
            out, self._left = self._left[: amt or None], self._left[amt or len(self._left) :]
            self.length -= len(out)
            return out

    plain_stream = object.__new__(pb.BoundaryStream)
    plain_stream._response = _NoRead1()  # type: ignore[assignment]
    plain_stream._meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=60.0))
    no_read1 = outcome(plain_stream.read)
    plain_stream._meter.stop()
    check(
        cid,
        f"a stand-in response without read1 is read with read ({no_read1!r})",
        no_read1 == b"hello",
    )
    # A boundary stream read broken after the watchdog fired is a deadline; before, a failure.
    stream_kinds = []
    for expire in (True, False):

        class _BrokenResponse:
            length = None

            def read1(self, _size: int) -> bytes:
                raise og.IncompleteRead(b"")

        broken_stream = object.__new__(pb.BoundaryStream)
        broken_stream._response = _BrokenResponse()  # type: ignore[assignment]
        broken_stream._meter = og.BodyMeter(lambda: None, og.BodyBudget(total_s=60.0))
        broken_stream._meter.expired = expire
        stream_kinds.append(type(outcome(partial(broken_stream.read, 10))).__name__)
        broken_stream._meter.stop()
    check(
        cid,
        f"a boundary stream read broken after the watchdog is BoundaryDeadlineError, before it "
        f"BoundaryTransportError ({stream_kinds})",
        stream_kinds == ["BoundaryDeadlineError", "BoundaryTransportError"],
    )

    # A buffered read that the watchdog breaks with an error (as TLS does when its socket is
    # shut down) is a deadline; the same error inside the budget is a transport failure.
    class _BrokenRead:
        status = 200
        length = None

        def read(self, _n: int) -> bytes:
            time.sleep(0.4)
            raise ConnectionResetError("the socket was shut down")

        def getheaders(self) -> list[tuple[str, str]]:
            return []

    class _NoSock:
        sock = None

        def close(self) -> None:
            pass

    real_open_fn = pb._open
    pb._open = lambda *_a, **_k: (_NoSock(), _BrokenRead())  # type: ignore[assignment]
    try:
        perform_kinds = [
            type(
                outcome(
                    partial(
                        pb._perform,
                        f"{BASE}/x",
                        cast(Any, None),
                        "GET",
                        {},
                        None,
                        5.0,
                        body_budget=og.BodyBudget(total_s=total),
                    )
                )
            ).__name__
            for total in (0.2, 30.0)
        ]
    finally:
        pb._open = real_open_fn

    class _QuietRead(_BrokenRead):
        def read(self, _n: int) -> bytes:
            time.sleep(0.4)
            return b"partial"

    pb._open = lambda *_a, **_k: (_NoSock(), _QuietRead())  # type: ignore[assignment]
    try:
        quiet_kind = type(
            outcome(
                partial(
                    pb._perform,
                    f"{BASE}/x",
                    cast(Any, None),
                    "GET",
                    {},
                    None,
                    5.0,
                    body_budget=og.BodyBudget(total_s=0.2),
                )
            )
        ).__name__
    finally:
        pb._open = real_open_fn
    check(
        cid,
        f"a buffered boundary read that returns quietly after the budget is spent is "
        f"BoundaryDeadlineError ({quiet_kind})",
        quiet_kind == "BoundaryDeadlineError",
    )
    check(
        cid,
        f"a buffered read broken after the watchdog is BoundaryDeadlineError, inside the budget "
        f"BoundaryTransportError ({perform_kinds})",
        perform_kinds == ["BoundaryDeadlineError", "BoundaryTransportError"],
    )
    before_floor_fetch = SERVER_STATS["connections"]
    floored_fetch = outcome(
        lambda: pb.boundary_fetch(
            declared,
            "source",
            f"{BASE}/fast",
            body_budget=og.BodyBudget(total_s=30.0, min_rate_bps=1000, window_s=0.5),
            **PROFILES,
        )
    )
    check(
        cid,
        f"boundary_fetch refuses a rate floor (its body is one read) before any socket "
        f"({type(floored_fetch).__name__})",
        type(floored_fetch) is pb.InvalidBoundaryRequestError
        and SERVER_STATS["connections"] == before_floor_fetch,
    )
    # Every entry point refuses a body budget that is not a BodyBudget, before any socket.
    not_a_budget: Any = (1.0, None, 20.0)
    refusers: tuple[tuple[str, Callable[[], Any]], ...] = (
        (
            "guarded_stream_fetch",
            partial(
                og.guarded_stream_fetch,
                f"{BASE}/fast",
                POLICY,
                method="GET",
                body_budget=not_a_budget,
            ),
        ),
        (
            "guarded_fetch",
            partial(og.guarded_fetch, f"{BASE}/fast", POLICY, body_budget=not_a_budget),
        ),
        (
            "boundary_fetch",
            partial(
                pb.boundary_fetch,
                declared,
                "source",
                f"{BASE}/fast",
                body_budget=not_a_budget,
                **PROFILES,
            ),
        ),
        (
            "open_boundary_stream",
            partial(
                pb.open_boundary_stream,
                declared,
                "source",
                f"{BASE}/fast",
                body_budget=not_a_budget,
                **PROFILES,
            ),
        ),
    )
    with _Installed(declared):
        refusers += (
            (
                "guarded_stream_fetch_in_boundary",
                partial(
                    pb.guarded_stream_fetch_in_boundary,
                    f"{BASE}/fast",
                    POLICY,
                    surface="source",
                    method="GET",
                    body_budget=not_a_budget,
                ),
            ),
            (
                "guarded_fetch_in_boundary",
                partial(
                    pb.guarded_fetch_in_boundary,
                    f"{BASE}/fast",
                    POLICY,
                    surface="source",
                    body_budget=not_a_budget,
                ),
            ),
        )
        before_floor = SERVER_STATS["connections"]
        floored = outcome(
            lambda: pb.guarded_fetch_in_boundary(
                f"{BASE}/fast",
                POLICY,
                surface="source",
                body_budget=og.BodyBudget(total_s=30.0, min_rate_bps=1000, window_s=0.5),
            )
        )
        check(
            cid,
            f"guarded_fetch_in_boundary refuses a rate floor (its body is one read) before any "
            f"socket ({type(floored).__name__})",
            type(floored) is og.OutboundGuardError
            and "total only" in str(floored)
            and SERVER_STATS["connections"] == before_floor,
        )
        # After the first byte the meter keeps watching: a body that then stalls is cut at
        # its total, not left to the socket timeout.
        got, took = timed(
            lambda: drain(
                pb.guarded_stream_fetch_in_boundary(
                    f"{BASE}/stall",
                    POLICY,
                    surface="source",
                    method="GET",
                    timeout=10.0,
                    body_budget=og.BodyBudget(total_s=0.5),
                )
            )
        )
        check(
            cid,
            f"in-boundary stream: a body that stalls after its first byte is BodyTooSlowError at "
            f"its total ({type(got).__name__}, {took:.2f} s)",
            isinstance(got, og.BodyTooSlowError) and took < 2.0,
        )
        for name, call in refusers:
            before_refusal = SERVER_STATS["connections"]
            got = outcome(call)
            check(
                cid,
                f"{name} refuses a body budget that is not a BodyBudget before any socket "
                f"({type(got).__name__})",
                isinstance(got, og.OutboundGuardError | pb.InvalidBoundaryRequestError)
                and "BodyBudget" in str(got)
                and SERVER_STATS["connections"] == before_refusal,
            )
    with _Installed(declared):
        got, took = timed(
            lambda: pb.guarded_stream_fetch_in_boundary(
                f"{BASE}/hdrip", POLICY, surface="source", method="GET", deadline=0.5
            )
        )
        check(
            cid,
            f"in-boundary stream: dripped headers are a marked OutboundGuardError ({type(got).__name__}, {took:.2f} s)",
            _header_deadline(got) and took < 2.0,
        )
        got, took = timed(
            lambda: pb.guarded_fetch_in_boundary(
                f"{BASE}/bdrip", POLICY, surface="source", body_budget=og.BodyBudget(total_s=0.5)
            )
        )
        check(
            cid,
            f"in-boundary buffered: a body past its total is BodyTooSlowError ({type(got).__name__}, {took:.2f} s)",
            isinstance(got, og.BodyTooSlowError) and took < 2.0,
        )
        floor = og.BodyBudget(total_s=30.0, min_rate_bps=1000, window_s=0.5)
        got, took = timed(
            lambda: drain(
                pb.guarded_stream_fetch_in_boundary(
                    f"{BASE}/slow", POLICY, surface="source", method="GET", body_budget=floor
                )
            )
        )
        check(
            cid,
            f"in-boundary stream: a body under its floor is BodyTooSlowError ({type(got).__name__}, {took:.2f} s)",
            isinstance(got, og.BodyTooSlowError) and took < 3.0,
        )
        got = outcome(
            lambda: drain(
                pb.guarded_stream_fetch_in_boundary(
                    f"{BASE}/fast", POLICY, surface="source", method="GET", body_budget=floor
                )
            )
        )
        check(
            cid, "in-boundary stream: an honest fast body with a floor is read whole", got == BODY
        )
    got, took = timed(
        lambda: drain(
            pb.open_boundary_stream(
                declared,
                "source",
                f"{BASE}/bdrip",
                body_budget=og.BodyBudget(total_s=0.5),
                **PROFILES,
            )
        )
    )
    check(
        cid,
        f"open_boundary_stream: a body past its total is BoundaryDeadlineError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, pb.BoundaryDeadlineError) and took < 2.0,
    )
    got, took = timed(
        lambda: drain(
            pb.open_boundary_stream(
                declared,
                "source",
                f"{BASE}/cdrip",
                body_budget=og.BodyBudget(total_s=0.5),
                **PROFILES,
            )
        )
    )
    check(
        cid,
        f"open_boundary_stream: a close-delimited body past its total is BoundaryDeadlineError, "
        f"never a clean end ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, pb.BoundaryDeadlineError) and took < 2.0,
    )
    for amt in (None, 4096):
        with pb.open_boundary_stream(declared, "source", f"{BASE}/short", **PROFILES) as cut:
            got = outcome(partial(cut.read, amt))
        check(
            cid,
            f"open_boundary_stream: a body cut short of its Content-Length is a transport "
            f"failure on the first read({amt}), never a short body ({type(got).__name__})",
            type(got) is pb.BoundaryTransportError,
        )
    got, took = timed(
        lambda: drain(
            pb.open_boundary_stream(
                declared,
                "source",
                f"{BASE}/slow",
                body_budget=og.BodyBudget(total_s=30.0, min_rate_bps=1000, window_s=0.5),
                **PROFILES,
            )
        )
    )
    check(
        cid,
        f"open_boundary_stream: a body under its floor is BoundaryDeadlineError long before its "
        f"total ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, pb.BoundaryDeadlineError) and took < 5.0,
    )
    got, took = timed(
        lambda: pb.boundary_fetch(declared, "source", f"{BASE}/hdrip", deadline=0.5, **PROFILES)
    )
    check(
        cid,
        f"boundary_fetch: dripped headers are BoundaryDeadlineError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, pb.BoundaryDeadlineError) and took < 2.0,
    )
    got, took = timed(
        lambda: pb.boundary_fetch(
            declared, "source", f"{BASE}/bdrip", body_budget=og.BodyBudget(total_s=0.5), **PROFILES
        )
    )
    check(
        cid,
        f"boundary_fetch: a body past its total is BoundaryDeadlineError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, pb.BoundaryDeadlineError) and took < 2.0,
    )
    got, took = timed(
        lambda: pb.urlopen_in_boundary(
            urllib.request.Request(f"{BASE}/hdrip"),
            boundary=declared,
            surface="source",
            timeout=5.0,
            deadline=0.5,
        )
    )
    check(
        cid,
        f"urlopen_in_boundary: dripped headers are a URLError over a TimeoutError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, urllib.error.URLError)
        and isinstance(got.reason, TimeoutError)
        and took < 2.0,
    )
    stream = pb.urlopen_in_boundary(
        urllib.request.Request(f"{BASE}/bdrip"),
        boundary=declared,
        surface="source",
        timeout=5.0,
        body_budget=og.BodyBudget(total_s=0.5),
    )
    got, took = timed(lambda: drain(stream))
    check(
        cid,
        f"urlopen_in_boundary: a body past its total is a TimeoutError ({type(got).__name__}, {took:.2f} s)",
        isinstance(got, TimeoutError) and took < 2.0,
    )
    before = SERVER_STATS["connections"]
    bads: tuple[Any, ...] = (None, math.nan, 0, True)
    for bad in bads:
        got = outcome(
            partial(
                pb.open_boundary_stream,
                declared,
                "source",
                f"{BASE}/fast",
                deadline=bad,
                **PROFILES,
            )
        )
        check(
            cid,
            f"open_boundary_stream refuses deadline={bad!r} before any socket ({type(got).__name__})",
            isinstance(got, pb.InvalidBoundaryRequestError),
        )
    check(
        cid, "no refused boundary call opened a connection", SERVER_STATS["connections"] == before
    )


# -- S / R: the dataset source transport and a REST page ---------------------------------------


def part_s() -> None:
    cid = "FTF-H012-P3-F1 S"
    for path, label in (("hdrip", "a header phase"), ("bdrip", "a body")):
        transport = s3.SourceTransport(POLICY, None, si.StepClock(0.6))

        def read(path: str = path, transport: Any = transport) -> bytes:
            stream = transport.open(f"{BASE}/{path}", {})
            try:
                out = b""
                while True:
                    data = stream.read(4096)
                    if not data:
                        return out
                    out += data
            finally:
                stream.close()

        got, took = timed(read)
        check(
            cid,
            f"{label} dripped past the step budget is source_too_slow ({getattr(got, 'code', got)!r}, {took:.2f} s)",
            isinstance(got, si.SourceIngestionError)
            and got.code == "source_too_slow"
            and got.transient
            and took < 2.0,
        )
    saved = (s3.SOURCE_MIN_RATE_BPS, s3.SOURCE_RATE_WINDOW_S)
    s3.SOURCE_MIN_RATE_BPS, s3.SOURCE_RATE_WINDOW_S = 1000, 0.5
    try:
        transport = s3.SourceTransport(POLICY, None, si.StepClock(30.0))
        stream = transport.open(f"{BASE}/slow", {})
        got, took = timed(lambda: [stream.read(4096) for _ in range(10_000)])
        stream.close()
    finally:
        s3.SOURCE_MIN_RATE_BPS, s3.SOURCE_RATE_WINDOW_S = saved
    check(
        cid,
        f"a body under the rate floor is source_too_slow well inside the step ({getattr(got, 'code', got)!r}, {took:.2f} s)",
        isinstance(got, si.SourceIngestionError) and got.code == "source_too_slow" and took < 3.0,
    )
    # A failure that is not a deadline stays a failure, never "too slow": a refused connection
    # (nothing listens on the port) and an in-boundary reset.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    closed = probe.getsockname()[1]
    probe.close()
    refused_policy = dataclasses.replace(POLICY, allowed_ports=frozenset({closed}))
    plain = s3.SourceTransport(refused_policy, None, si.StepClock(30.0))
    got = outcome(lambda: plain.fetch(f"http://127.0.0.1:{closed}/x", refused_policy))
    check(
        cid,
        f"a refused listing connection is a plain transport failure, not source_too_slow "
        f"({type(got).__name__}: {got})",
        type(got) is og.OutboundGuardError and not got.deadline_expired,
    )
    bounded = s3.SourceTransport(POLICY, _boundary(), si.StepClock(30.0))
    got = outcome(lambda: bounded.fetch(f"{BASE}/reset", POLICY))
    check(
        cid,
        f"an in-boundary listing the server resets is a plain transport failure, not "
        f"source_too_slow ({type(got).__name__}: {got})",
        type(got) is og.OutboundGuardError and not got.deadline_expired,
    )
    bounded = s3.SourceTransport(POLICY, _boundary(), si.StepClock(0.6))
    got = outcome(lambda: bounded.fetch(f"{BASE}/hdrip", POLICY))
    check(
        cid,
        f"an in-boundary listing whose headers drip past the step is source_too_slow "
        f"({getattr(got, 'code', got)!r})",
        isinstance(got, si.SourceIngestionError) and got.code == "source_too_slow",
    )

    # A mid-body failure that is not a deadline stays that failure, never a quiet end.
    class _Failing:
        status = 200
        headers: dict[str, str] = {}

        def read_chunk(self, _size: int) -> bytes:
            raise og.OutboundGuardError("connection reset mid-body")

    got = outcome(lambda: s3._GuardedStream(_Failing()).read(4096))
    check(
        cid,
        f"a stream read that fails for another reason raises that failure, not source_too_slow "
        f"and not an empty read ({type(got).__name__})",
        type(got) is og.OutboundGuardError,
    )
    # The in-boundary stream: headers or a body dripped past the step are source_too_slow.
    for path, label in (("hdrip", "headers"), ("bdrip", "a body")):
        inside = s3.SourceTransport(POLICY, _boundary(), si.StepClock(0.6))

        def pull(path: str = path, inside: Any = inside) -> bytes:
            stream = inside.open(f"{BASE}/{path}", {})
            try:
                out = b""
                while True:
                    data = stream.read(4096)
                    if not data:
                        return out
                    out += data
            finally:
                stream.close()

        got, took = timed(pull)
        check(
            cid,
            f"an in-boundary stream whose {label} drip past the step is source_too_slow "
            f"({getattr(got, 'code', got)!r}, {took:.2f} s)",
            getattr(got, "code", None) == "source_too_slow" and took < 2.0,
        )
    marked = og.OutboundGuardError("deadline")
    marked.deadline_expired = True
    verdicts = [
        s3._refusal(e).code
        for e in (
            pb.BoundaryDeadlineError("x"),
            marked,
            og.BodyTooSlowError("x"),
            og.OutboundGuardError("reset"),
            pb.BoundaryTransportError("reset"),
        )
    ]
    check(
        cid,
        f"a request that never got an answer: each deadline kind is source_too_slow, any other "
        f"failure source_unavailable ({verdicts})",
        verdicts == ["source_too_slow"] * 3 + ["source_unavailable"] * 2,
    )
    before = SERVER_STATS["connections"]
    spent = s3.SourceTransport(POLICY, None, si.StepClock(0.0))
    got = outcome(lambda: spent.open(f"{BASE}/fast", {}))
    got2 = outcome(lambda: spent.fetch(f"{BASE}/fast", POLICY))
    check(
        cid,
        "a spent step budget is source_too_slow before any socket (stream and listing)",
        getattr(got, "code", None) == "source_too_slow"
        and getattr(got2, "code", None) == "source_too_slow"
        and SERVER_STATS["connections"] == before,
    )
    transport = s3.SourceTransport(POLICY, None, si.StepClock(0.6))
    got, took = timed(lambda: transport.fetch(f"{BASE}/hdrip", POLICY))
    check(
        cid,
        f"a listing page whose headers drip is source_too_slow ({getattr(got, 'code', got)!r}, {took:.2f} s)",
        getattr(got, "code", None) == "source_too_slow" and took < 2.0,
    )
    check(
        cid,
        "the floor and the budget are the named constants, in one place",
        (si.STEP_BUDGET_S, si.SOURCE_MIN_RATE_BPS, si.SOURCE_RATE_WINDOW_S)
        == (240.0, 32 * 1024, 20.0)
        and s3.SOURCE_MIN_RATE_BPS is si.SOURCE_MIN_RATE_BPS,
    )


def _no_sleep(_seconds: float) -> None:
    return None


def _rest_grant(path: str) -> rest.RestSourceGrant:
    grant = rest.parse_rest_source_grant(
        {
            "endpoint": "https://api.example/v1/items",
            "params": {},
            "records_field": "items",
            "cursor_field": "next",
            "cursor_param": "after",
            "page_size_param": "limit",
            "page_size": 2,
            "version_header": "X-Snapshot-Id",
            "auth_header": "Authorization",
            "fields": None,
        },
        '{"value": "Bearer t"}',
        source_type="api",
    )
    # The real guard against the local server: only the address changes.
    return dataclasses.replace(
        grant, scheme="http", host="127.0.0.1", port=PORT, endpoint=f"{BASE}/rest/{path}"
    )


def part_r() -> None:
    cid = "FTF-H012-P3-F1 R"
    for path, label in (("hdrip", "headers"), ("bdrip", "body")):
        grant = _rest_grant(path)
        transport = s3.SourceTransport(POLICY, None, si.StepClock(0.6))
        got, took = timed(partial(rest.snapshot_rest_source, grant, transport, sleep=_no_sleep))
        check(
            cid,
            f"a REST page whose {label} drip is source_too_slow ({getattr(got, 'code', got)!r}, {took:.2f} s)",
            getattr(got, "code", None) == "source_too_slow" and took < 2.0,
        )
    grant = _rest_grant("fast")
    transport = s3.SourceTransport(POLICY, None, si.StepClock(30.0))
    pinned = rest.snapshot_rest_source(grant, transport, sleep=lambda s: None)
    lines = b"".join(c.data for c in rest.rest_extract_chunks(grant, pinned, transport, None))
    check(cid, "an honest REST page is read through the real guard", lines.count(b"\n") == 2)


# -- E: the step -------------------------------------------------------------------------------


def part_e() -> None:
    cid = "FTF-H012-P3-F1 E"
    # The live step passes its own clock's soft stop to the extract loop.
    from app.datasets import dataset_source_ingestion_service as live

    made: list[si.StepClock] = []
    handed: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def spy(_chunks: Any, _progress: Any, **kwargs: Any) -> Any:
        handed.update(kwargs)
        raise _Stop

    def step_clock() -> si.StepClock:
        made.append(si.StepClock(10.0))
        return made[-1]

    live_runtime = cast(
        Any,
        types.SimpleNamespace(
            step_clock=step_clock,
            storage=types.SimpleNamespace(client=lambda: None, bucket="b"),
            max_parts_per_step=3,
            clock=lambda: None,
        ),
    )
    live_plan = cast(
        Any,
        types.SimpleNamespace(
            watermark=si.ExtractProgress(position=None).to_json(),
            upload_id=None,
            part_size=si.MIN_PART_BYTES,
            key="k",
            ids=(),
            token="t",
        ),
    )
    saved_live = (live.advance_extract, live._reader, live._ensure_upload)
    setattr(live, "advance_extract", spy)  # noqa: B010 -- a spy on the live module
    setattr(live, "_reader", lambda *_a: (lambda _p: iter(()), None))  # noqa: B010
    setattr(live, "_ensure_upload", lambda _r, _p, progress: ("u", progress))  # noqa: B010
    try:
        outcome(
            lambda: live._advance(
                cast(Any, None), cast(Any, None), live_plan, live_runtime, cast(Any, None)
            )
        )
    finally:
        live.advance_extract, live._reader, live._ensure_upload = saved_live
    stop = handed.get("should_stop")
    check(
        cid,
        f"the live step stops the extract at its own clock's soft stop ({stop})",
        len(made) == 1
        and getattr(stop, "__self__", None) is made[0]
        and getattr(stop, "__func__", None) is si.StepClock.past_soft_stop,
    )
    # The runtime hands each transport the step's own clock, or a fresh one on its budget.
    from app.datasets import dataset_source_ingestion_service as svc

    runtime = svc.IngestionRuntime(
        storage=cast(Any, None), secret_config=cast(Any, None), step_budget_s=7.0
    )
    s3_grant = s3.parse_s3_source_grant(
        {
            "endpoint": "https://s3.customer.example:9443",
            "region": "eu-west-1",
            "bucket": "corp-data",
            "prefix": "teams/a/",
        },
        '{"access_key_id": "AKIDEXAMPLE", "secret_access_key": "SECRETEXAMPLE"}',
    )
    given = si.StepClock(3.0)
    makers: tuple[tuple[Callable[..., Any], Any], ...] = (
        (runtime.transport, s3_grant),
        (runtime.rest_transport, _rest_grant("clock")),
    )
    for make, grant in makers:
        own, passed = make(grant), make(grant, given)
        check(
            cid,
            f"{make.__name__}: a passed clock is used as is; none gets a fresh one on the "
            f"runtime's budget ({own.clock.remaining():.2f} s)",
            passed.clock is given
            and isinstance(own.clock, si.StepClock)
            and own.clock is not given
            and 6.0 < own.clock.remaining() <= 7.0,
        )
    part = si.MIN_PART_BYTES

    def chunks(_position: object) -> Any:
        for n in range(4):
            yield si.ExtractChunk(b"a" * part, n)

    stored: list[int] = []

    def upload(number: int, _data: bytes) -> str:
        stored.append(number)
        return f"e{number}"

    progress = si.advance_extract(
        chunks,
        si.ExtractProgress(position=None),
        part_bytes=part,
        max_parts=4,
        upload_part=upload,
        commit=lambda p: None,
        should_stop=lambda: True,
    )
    check(
        cid,
        f"past its soft stop a step ends after the part it stored ({stored})",
        stored == [1] and not progress.done,
    )
    clock_now = [0.0]
    clock = si.StepClock(10.0, now=lambda: clock_now[0])
    clock_now[0] = 4.9
    soft_before = clock.past_soft_stop()
    clock_now[0] = 5.0
    check(cid, "the soft stop is half the budget", not soft_before and clock.past_soft_stop())
    clock_now[0] = 10.0
    got = outcome(clock.require)
    check(
        cid,
        "a spent clock is source_too_slow",
        getattr(got, "code", None) == "source_too_slow" and got.transient,
    )
    base = si.ExtractProgress(position=[0, 0]).to_json()
    once = store._stalled(dict(base), base)
    twice = store._stalled(once, base)
    moved = dict(once, bytes_written=5, parts=[[1, 5, "e"]])
    reset = store._stalled(moved, base)
    check(
        cid,
        f"a blocked step that stored nothing counts ({once.get('stalled_steps')}, {twice.get('stalled_steps')}); one that stored something resets ({reset.get('stalled_steps', 0)})",
        once.get("stalled_steps") == 1
        and twice.get("stalled_steps") == 2
        and "stalled_steps" not in reset,
    )
    check(
        cid,
        "a watermark with its stall count round-trips, and a stored part resets it",
        si.ExtractProgress.from_json(twice).stalled_steps == 2
        and si.ExtractProgress.from_json(twice).to_json() == twice
        and isinstance(
            outcome(lambda: si.ExtractProgress.from_json({**base, "stalled_steps": 0})),
            si.SourceIngestionError,
        )
        and isinstance(
            outcome(lambda: si.ExtractProgress.from_json({**base, "stalled_steps": -1})),
            si.SourceIngestionError,
        ),
    )
    stalled = si.ExtractProgress.from_json(twice)
    after = si.advance_extract(
        chunks,
        stalled,
        part_bytes=part,
        max_parts=1,
        upload_part=lambda n, d: f"e{n}",
        commit=lambda p: None,
    )
    check(
        cid,
        "a step that stores a part drops the stall count",
        after.stalled_steps == 0 and "stalled_steps" not in after.to_json(),
    )


# -- P: PostgreSQL -----------------------------------------------------------------------------


class _FakeConn:
    def __init__(self, sock: socket.socket) -> None:
        self.pgconn = type("P", (), {"socket": sock.fileno()})()


def part_p() -> None:
    cid = "FTF-H012-P3-F1 P"
    seen: dict[str, Any] = {}

    def connect(**kwargs: Any) -> Any:
        seen.update(kwargs)
        raise psycopg.OperationalError("stop here")

    grant = pg.parse_postgres_source_grant(
        {
            "host": "10.20.0.5",
            "port": 5432,
            "database": "crm",
            "schema": "app",
            "table": "tickets",
            "columns": ["id", "subject"],
            "key_column": "id",
            "filters": [],
            "sslmode": "verify-full",
        },
        '{"username": "reader", "password": "pw"}',
    )
    outcome(lambda: pg.connect_source(grant, "10.0.0.1", timeout_ms=1000, connect=connect))
    check(
        cid,
        f"every source connection carries the keepalive and tcp_user_timeout bounds ({ {k: seen.get(k) for k in pg.SOURCE_KEEPALIVES} })",
        all(seen.get(k) == v for k, v in pg.SOURCE_KEEPALIVES.items())
        and pg.SOURCE_KEEPALIVES["tcp_user_timeout"] > 0
        and pg.SOURCE_KEEPALIVES["keepalives"] == 1,
    )
    left, right = socket.socketpair()
    watchdog = pg._SocketWatchdog(si.StepClock(0.3))
    watchdog.start(_FakeConn(right))
    got, took = timed(lambda: right.recv(1))
    watchdog.stop()
    verdict = watchdog.verdict(
        psycopg.OperationalError("server closed the connection unexpectedly")
    )
    check(
        cid,
        f"the watchdog wakes a blocked read at the step budget ({got!r}, {took:.2f} s) and it is source_too_slow",
        got == b""
        and took < 1.5
        and watchdog.expired
        and verdict.code == "source_too_slow"
        and verdict.transient,
    )
    left.close()
    right.close()
    quiet = pg._SocketWatchdog(si.StepClock(30.0))
    check(
        cid,
        "a driver error before the budget is the driver's own verdict, not source_too_slow",
        quiet.verdict(psycopg.OperationalError("x")).code != "source_too_slow",
    )
    # A timer that fires after the step stopped it (a race with stop) does nothing.
    raced = pg._SocketWatchdog(si.StepClock(30.0))
    pair = socket.socketpair()
    raced.start(_FakeConn(pair[1]))
    raced.stop()
    raced._fire()
    pair[0].sendall(b"x")
    still_open = pair[1].recv(1) == b"x"
    pair[0].close()
    pair[1].close()
    check(
        cid,
        f"a watchdog fired after stop() marks nothing and leaves the socket open "
        f"({raced.expired}, {still_open})",
        not raced.expired and still_open,
    )
    pages: list[str] = []

    class _Conn:
        pgconn = type("P", (), {"socket": -1})()
        read_only = False
        isolation_level = None

        def transaction(self) -> Any:
            return _Null()

        def cursor(self) -> Any:
            return _Cursor()

        def close(self) -> None:
            pass

    class _Null:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_a: object) -> None:
            return None

    class _Cursor(_Null):
        def __enter__(self) -> Any:
            return self

        def execute(self, query: Any, params: Any = None) -> None:
            pages.append(str(query)[:20])

        def fetchone(self) -> Any:
            return ("on",)

        def fetchall(self) -> Any:
            return [(1, '{"v":1}')]

    snapshot = pg.PostgresSnapshot(
        key_type="int", row_count=10, extract_bytes=80, fingerprint="1", captured_at="x"
    )
    clock_now = [0.0]
    clock = si.StepClock(5.0, now=lambda: clock_now[0])

    def run() -> Any:
        rows = pg.postgres_extract_chunks(
            grant, snapshot, "10.0.0.1", None, connect=lambda **k: _Conn(), page_rows=1, step=clock
        )
        out = [next(rows)]
        clock_now[0] = 5.0
        out.append(next(rows))
        return out

    got = outcome(run)
    check(
        cid,
        f"a spent step budget stops before the next page ({getattr(got, 'code', got)!r})",
        getattr(got, "code", None) == "source_too_slow",
    )

    # The read-only check is bounded too: a failure there after the watchdog fired is
    # source_too_slow; without a watchdog it is the driver's own verdict.
    class _StallCursor(_Cursor):
        def execute(self, query: Any, params: Any = None) -> None:
            time.sleep(0.3)
            raise psycopg.OperationalError("server closed the connection unexpectedly")

    class _Stalled(_Conn):
        def cursor(self) -> Any:
            return _StallCursor()

    fired = pg._SocketWatchdog(si.StepClock(0.05))
    got = outcome(
        lambda: pg.connect_source(
            grant, "10.0.0.1", timeout_ms=1000, connect=lambda **k: _Stalled(), watchdog=fired
        )
    )
    fired.stop()
    plain = outcome(
        lambda: pg.connect_source(
            grant, "10.0.0.1", timeout_ms=1000, connect=lambda **k: _Stalled()
        )
    )
    check(
        cid,
        f"a read-only check cut by the watchdog is source_too_slow; without one it is the "
        f"driver's verdict ({getattr(got, 'code', got)!r}, {getattr(plain, 'code', plain)!r})",
        getattr(got, "code", None) == "source_too_slow"
        and isinstance(plain, si.SourceIngestionError)
        and plain.code != "source_too_slow",
    )
    refused = outcome(
        lambda: next(
            pg.postgres_extract_chunks(
                grant, snapshot, "10.0.0.1", None, connect=connect, step=si.StepClock(5.0)
            )
        )
    )
    check(
        cid,
        f"an extract whose connection fails is the driver's typed verdict "
        f"({type(refused).__name__}: {getattr(refused, 'code', refused)!r})",
        isinstance(refused, si.SourceIngestionError),
    )


def part_x() -> None:
    cid = "FTF-H012-P3-F1 X"
    # A Hugging Face model file is read whole: its body total is what is left of the 200 MiB
    # acquisition budget at 1 MiB/s; the small revision lookup keeps the default.
    from app.artifacts import hugging_face_artifact_resolver as hf

    budgets: list[tuple[str, Any]] = []

    def hub(url: str, _policy: Any, **kwargs: Any) -> og.GuardedResponse:
        budgets.append((url.rsplit("/", 1)[-1], kwargs.get("body_budget")))
        body = (
            json.dumps({"sha": "a" * 40, "siblings": [{"rfilename": "model.safetensors"}]}).encode()
            if "/api/models/" in url
            else b"x" * 1024
        )
        return og.GuardedResponse(status=200, headers={}, body=body, final_url=url)

    outcome(
        lambda: hf.resolve_huggingface_snapshot(
            "org/model",
            "a" * 40,
            trust_remote_code_allowed=False,
            fetch=hub,
            security_profile="standard",
        )
    )
    # The second file's total is what is left after the first, never below the default: with
    # a 61 MiB budget and a 2 MiB first file, 59 MiB is left, so the second gets 60 s.
    mib = 1024 * 1024
    second: list[Any] = []

    def two_files(url: str, _policy: Any, **kwargs: Any) -> og.GuardedResponse:
        second.append(kwargs.get("body_budget"))
        body = (
            json.dumps(
                {
                    "sha": "b" * 40,
                    "siblings": [{"rfilename": "a.safetensors"}, {"rfilename": "b.safetensors"}],
                }
            ).encode()
            if "/api/models/" in url
            else b"y" * (2 * mib)
        )
        return og.GuardedResponse(status=200, headers={}, body=body, final_url=url)

    saved_max = hf.MAX_TOTAL_ACQUIRED_BYTES
    hf.MAX_TOTAL_ACQUIRED_BYTES = 61 * mib
    try:
        outcome(
            lambda: hf.resolve_huggingface_snapshot(
                "org/model",
                "b" * 40,
                trust_remote_code_allowed=False,
                fetch=two_files,
                security_profile="standard",
            )
        )
    finally:
        hf.MAX_TOTAL_ACQUIRED_BYTES = saved_max
    totals = [getattr(b, "total_s", None) for b in second]
    check(
        cid,
        f"a later model file gets what is left of the budget, never below the default ({totals})",
        totals == [None, 61.0, 60.0],
    )
    check(
        cid,
        f"a Hugging Face model file gets the acquisition budget at 1 MiB/s; the revision lookup "
        f"the default ({budgets})",
        len(budgets) == 2
        and budgets[0][1] is None
        and getattr(budgets[1][1], "total_s", None) == 200.0
        and getattr(budgets[1][1], "min_rate_bps", 0) is None,
    )
    from packages.litellm_client import gateway_transport as gt

    from app.artifacts import private_s3_artifact_resolver as art
    from app.services import storage_semantics_client as sc

    seen: dict[str, Any] = {}
    saved_stream = (gt.guarded_stream_fetch, pb.guarded_stream_fetch_in_boundary)

    def capture(url: str, policy: Any, **kw: Any) -> None:
        seen["gateway"] = kw

    # Either path: the plain guard, or the boundary's (taken once the boundary module is loaded).
    gt.guarded_stream_fetch = capture  # type: ignore[assignment]
    pb.guarded_stream_fetch_in_boundary = capture
    try:
        gt.gateway_stream_fetch(f"{BASE}/fast", POLICY, method="POST")
    finally:
        gt.guarded_stream_fetch, pb.guarded_stream_fetch_in_boundary = saved_stream
    budget = seen.get("gateway", {}).get("body_budget")
    check(
        cid,
        f"a streamed gateway completion: 600 s total, no rate floor ({budget!r})",
        isinstance(budget, og.BodyBudget)
        and budget.total_s == 600.0
        and budget.min_rate_bps is None,
    )
    saved_open = sc.urlopen_in_boundary
    sc.urlopen_in_boundary = lambda request, **kw: seen.update(storage=kw)
    try:
        client = sc.S3Client(
            sc.S3Endpoint("http", "127.0.0.1", PORT), sc.S3Credentials("k", "s"), boundary=None
        )
        client._open(
            urllib.request.Request(f"{BASE}/b/k", data=b"z" * (2 * 1024 * 1024), method="PUT")
        )
    finally:
        sc.urlopen_in_boundary = saved_open
    storage = seen.get("storage", {})
    check(
        cid,
        f"the object store streams with a 1 MiB/s floor, and a 2 MiB upload gets 2 s more than the header deadline ({storage.get('deadline')}, {storage.get('body_budget')!r})",
        storage.get("body_budget") == sc.STORAGE_BODY
        and sc.STORAGE_BODY.min_rate_bps == 1024 * 1024
        and storage.get("deadline") == og.HEADER_DEADLINE_S + 2.0,
    )
    calls: list[dict[str, Any]] = []

    def fake_fetch(url: str, policy: Any, **kw: Any) -> Any:
        calls.append(kw)
        raise og.OutboundGuardError("stop")

    connection = art.PrivateS3ConnectionConfig(
        endpoint=sc.S3Endpoint("http", "127.0.0.1", PORT),
        credentials=sc.S3Credentials("k", "s"),
        expected_bucket="sovra-models",
        tenant_key_prefix="t/",
    )
    for size in (1024, 10 * 1024**3):
        outcome(
            partial(
                art.resolve_private_s3_object,
                "s3://sovra-models/t/model.bin",
                "v1",
                connection=connection,
                expected_size_bytes=size,
                fetch=fake_fetch,
            )
        )
    small, large = (calls + [{}, {}])[:2]
    check(
        cid,
        f"a small artifact keeps the guard's default; a 10 GiB one gets 10240 s at 1 MiB/s ({small.get('body_budget')!r}, {large.get('body_budget')!r})",
        "body_budget" not in small
        and isinstance(large.get("body_budget"), og.BodyBudget)
        and large["body_budget"].total_s == 10 * 1024**3 / art.ARTIFACT_MIN_RATE_BPS == 10240.0,
    )


# Under the mutation gate only: the part that exercises the mutated file runs first, so a
# killed mutant fails in its own part instead of after the whole proof. Every part still runs
# when the first one passes, so the result never changes, only how soon a failure is seen.
PARTS_BY_FILE: dict[str, str] = {
    "packages/security/outbound_guard.py": "gbx",
    "packages/security/privacy_boundary.py": "bs",
    "apps/api/app/datasets/source_s3.py": "sr",
    "apps/api/app/datasets/source_ingestion.py": "es",
    "apps/api/app/datasets/dataset_source_ingestion_service.py": "e",
    "apps/api/app/datasets/dataset_source_ingestion_store.py": "e",
    "apps/api/app/datasets/source_postgres.py": "p",
    "packages/litellm_client/gateway_transport.py": "x",
    "apps/api/app/services/storage_semantics_client.py": "x",
    "apps/api/app/artifacts/private_s3_artifact_resolver.py": "x",
    "apps/api/app/artifacts/hugging_face_artifact_resolver.py": "x",
}


def _part_order() -> str:
    order = "gbsrexp"
    if not FAIL_FAST:
        return order
    try:
        changed = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return order
    first = "".join(PARTS_BY_FILE.get(name, "") for name in changed)
    return "".join(dict.fromkeys(first + order))


def main() -> int:
    parts = {
        "g": part_g,
        "b": part_b,
        "s": part_s,
        "r": part_r,
        "e": part_e,
        "x": part_x,
        "p": part_p,
    }
    for name in _part_order():
        parts[name]()
    if FAILURES:
        print(f"FTF-H012-P3-F1: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H012-P3-F1 task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
