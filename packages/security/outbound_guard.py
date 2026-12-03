"""FTF-H006 -- shared outbound connection guard (Section 65.4).

This is the *only* module in this repository allowed to open an outbound
HTTP(S) socket on a caller-supplied host. It never trusts a hostname's
string shape: every destination is resolved (or, for an IP literal in any
accepted encoding, normalized) and validated by
`packages.security.url_policy` immediately before the socket connects,
and the connection is pinned to the exact validated address -- a later,
separate DNS lookup can never substitute a different (possibly
disallowed) address for the one this module actually checked
(DNS-rebinding defense). Every followed redirect re-enters this same
validate-then-pin path from scratch; redirects are not followed at all
unless the caller's policy explicitly opts in.

This module never fabricates a response, swallows a connection error into
a fake success, or ignores a certificate the callers's default TLS
context would reject -- see `_PinnedHTTPSConnection`, which always wraps
with the real hostname as `server_hostname` so certificate validation
runs unmodified.
"""

from __future__ import annotations

import ipaddress
import math
import socket
import ssl
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead
from typing import Final
from urllib.parse import urljoin

from packages.security.url_policy import (
    ConnectionPolicy,
    OutboundPolicyError,
    default_port_for_scheme,
    normalize_host_literal,
    validate_resolved_address,
    validate_url_shape,
)

__all__ = [
    "BodyBudget",
    "BodyMeter",
    "BodyTooSlowError",
    "FETCH_BODY",
    "GuardDeadlineError",
    "header_deadline_error",
    "HEADER_DEADLINE_S",
    "STREAM_BODY",
    "OutboundGuardError",
    "ResponseTooLargeError",
    "StreamCutError",
    "GuardedResponse",
    "GuardedStreamResponse",
    "resolve_and_validate",
    "guarded_fetch",
    "guarded_stream_fetch",
]

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class OutboundGuardError(Exception):
    """A connection-level failure (DNS/socket/TLS), distinct from a policy
    denial. `OutboundPolicyError` (from `url_policy`) is let propagate
    unwrapped for policy denials, so callers can tell "not authorized"
    apart from "authorized but unreachable" without string matching.

    `deadline_expired` is True when the call ran past its time budget (FTF-H012-P3-F1). The
    connect / TLS / status-line / headers phase past its `deadline` raises this exact type
    with the mark set, so callers pinned to the exact type keep their behaviour; a body past
    its `BodyBudget` raises the `BodyTooSlowError` subclass. A caller that owes its own user a
    "too slow" outcome tests the mark."""

    deadline_expired: bool = False


class StreamCutError(OutboundGuardError, ConnectionError):
    """A streamed response that ended, or failed mid-read, while its declared bytes were
    still owed (FTF-H027-P4c): a failed fetch, never a complete stream. Also a
    `ConnectionError`, so a caller that classifies a mid-stream socket failure (an `OSError`)
    still classifies it instead of letting it escape."""


class GuardDeadlineError(OutboundGuardError):
    """A body that ran past its time budget (FTF-H012-P3-F1); the base of
    `BodyTooSlowError`. A subclass of `OutboundGuardError`, so existing handlers still see a
    failed fetch. The header phase's expiry is a plain `OutboundGuardError` with
    `deadline_expired` set (see there): test `deadline_expired`, not this type."""

    deadline_expired = True


def header_deadline_error(hostname: str) -> OutboundGuardError:
    """The header phase past its `deadline`: the exact `OutboundGuardError` type, marked."""
    exc = OutboundGuardError(f"connection to {hostname!r} exceeded the call deadline")
    exc.deadline_expired = True
    return exc


class BodyTooSlowError(GuardDeadlineError):
    """A response body that ran past its `BodyBudget`: its total time, or its minimum
    average rate over a window. The connection is already shut down."""


class ResponseTooLargeError(OutboundGuardError):
    """The response body exceeded the caller's `max_bytes` (FTF-H027-P4c). Raised after
    reading at most `max_bytes + 1` bytes, so an oversized or endless body never fills
    memory. A subclass of `OutboundGuardError`, so existing handlers still see a failed
    fetch; a caller that knows the expected size catches it first and names the
    mismatch instead of reporting an unreachable endpoint."""


def check_max_bytes(max_bytes: object) -> None:
    """`max_bytes` is None or a non-negative int. Checked before any socket opens."""
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("max_bytes must be a non-negative int")


def read_capped(
    read: Callable[..., bytes],
    max_bytes: int | None,
    owed: Callable[[], int | None] | None = None,
) -> bytes:
    """`read()` the whole body, or at most `max_bytes + 1` bytes and refuse a body that
    is larger. `owed` reports the bytes the response still owes of its declared length:
    a capped read that comes back short while bytes are owed is a connection cut off
    mid-body (`OutboundGuardError`), never a complete body (http.client's `read(amt)`
    returns the short read quietly). The error is http.client's own `IncompleteRead`,
    exactly what an uncapped `read()` raises for the same cut, so a caller sees one
    behaviour whatever `max_bytes` it passed."""
    check_max_bytes(max_bytes)
    if max_bytes is None:
        return bytes(read())
    data = bytes(read(max_bytes + 1))
    if len(data) > max_bytes:
        raise ResponseTooLargeError("response body exceeds the caller's size limit")
    remaining = owed() if owed is not None else None
    if remaining:
        raise IncompleteRead(data, remaining)
    return data


@dataclass(frozen=True)
class GuardedResponse:
    status: int
    headers: dict[str, str]
    body: bytes
    final_url: str


def resolve_and_validate(
    hostname: str, port: int, policy: ConnectionPolicy
) -> list[tuple[int, str]]:
    """Resolves `hostname` via real DNS and validates *every* returned
    address against `policy`, failing closed if any one of them is
    disallowed -- a caller cannot be routed to a safe address on one
    attempt and an attacker-controlled address the query happens to
    return on the next, since both would already have to pass here in the
    same resolution. Returns the deduplicated (family, ip_str) pairs in
    the order the resolver returned them.
    """
    try:
        addrinfo = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise OutboundGuardError(f"DNS resolution failed for {hostname!r}: {exc}") from exc

    ordered: dict[str, int] = {}
    for family, _socktype, _proto, _canonname, sockaddr in addrinfo:
        ip_str = sockaddr[0]
        if ip_str not in ordered:
            ordered[ip_str] = family

    if not ordered:
        raise OutboundGuardError(f"DNS resolution for {hostname!r} returned no addresses")

    for ip_str in ordered:
        validate_resolved_address(hostname, ipaddress.ip_address(ip_str), policy)

    return [(family, ip_str) for ip_str, family in ordered.items()]


class _PinnedHTTPConnection(HTTPConnection):
    """An HTTPConnection whose `connect()` dials a pre-validated IP address
    directly, rather than re-resolving `self.host` (which stays the real
    hostname, so the Host header this class sends is still correct)."""

    def __init__(self, hostname: str, pinned_ip: str, port: int, timeout: float) -> None:
        super().__init__(hostname, port, timeout=timeout)
        self._pinned_ip = pinned_ip
        self._deadline_expired = threading.Event()

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        _refuse_if_deadline_expired(self)


class _PinnedHTTPSConnection(HTTPSConnection):
    """As `_PinnedHTTPConnection`, but wraps the pinned-address socket with
    TLS using the real hostname as `server_hostname` -- certificate
    validation runs exactly as it would for a normal, non-pinned
    connection to that hostname."""

    def __init__(
        self, hostname: str, pinned_ip: str, port: int, timeout: float, context: ssl.SSLContext
    ) -> None:
        super().__init__(hostname, port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._tls_context = context
        self._deadline_expired = threading.Event()

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        # `wrap_socket` detaches `raw_sock`, so a watchdog that fires while the
        # handshake runs has nothing to shut down; the expiry flag is checked
        # once the handshake returns instead.
        self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self.host)
        _refuse_if_deadline_expired(self)


def _refuse_if_deadline_expired(conn: HTTPConnection) -> None:
    """Called right after a connection's socket is assigned. The watchdog sets
    `_deadline_expired` BEFORE it aborts, so either its abort saw the socket
    or this check sees the flag -- the status line and headers are never read
    on a connection whose total deadline has already passed."""
    event = getattr(conn, "_deadline_expired", None)
    if event is not None and event.is_set():
        _abort_connection(conn)
        raise OSError("call deadline exceeded before the connection was established")


# FTF-H012-P3-F1 -- no exchange is unbounded in time. Every per-operation `timeout` bounds
# only one socket read or write, so a server that sends one byte per interval could hold a
# call open forever. Every entry point therefore also has:
#   * `deadline` -- one total for connect + TLS + status line + headers. 60 s: six times the
#     default per-operation timeout (10 s) and twice the largest one any caller passes (30 s),
#     so an honest slow server is not cut. `None` is refused: there is no unbounded option.
#   * a `BodyBudget` for the body -- a total, and optionally a minimum average rate over a
#     window. A non-stream fetch reads small, capped bodies (FETCH_BODY: 60 s, so one fetch
#     is at most 120 s); a stream defaults to STREAM_BODY (300 s, under the 5-minute leases
#     that call it). A caller that streams a large body passes its own budget with a rate
#     floor (`min_rate_bps`), so a drip is cut while a big honest download is not.
HEADER_DEADLINE_S: Final = 60.0
FETCH_BODY_S: Final = 60.0
STREAM_BODY_S: Final = 300.0
RATE_WINDOW_S: Final = 20.0


def _check_seconds(value: object, name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise OutboundGuardError(f"{name} must be a positive finite number of seconds")
    return float(value)


@dataclass(frozen=True)
class BodyBudget:
    """How long a response body may take. `total_s` bounds the whole body (a watchdog shuts
    the connection down when it is spent, so a blocked read returns). `min_rate_bps`, when
    set, is a floor on the average rate over any `window_s` span once the first window has
    passed: a drip is cut there, while an honest large download at or above the floor is not.
    Both are checked on every streamed read; an expired budget raises `BodyTooSlowError`.
    A non-stream fetch reads its capped body in one read, so only `total_s` applies there
    and a `min_rate_bps` is refused: size its total from the body's size instead."""

    total_s: float = STREAM_BODY_S
    min_rate_bps: int | None = None
    window_s: float = RATE_WINDOW_S

    def __post_init__(self) -> None:
        _check_seconds(self.total_s, "total_s")
        _check_seconds(self.window_s, "window_s")
        rate = self.min_rate_bps
        if rate is not None and (isinstance(rate, bool) or not isinstance(rate, int) or rate <= 0):
            raise OutboundGuardError("min_rate_bps must be a positive whole number of bytes")


FETCH_BODY: Final = BodyBudget(total_s=FETCH_BODY_S)
STREAM_BODY: Final = BodyBudget()


class BodyMeter:
    """Enforces one `BodyBudget` on one response body. `abort` shuts the connection down (it
    must wake a blocked read); it is called from the watchdog when the total is spent. Call
    `check(n)` after every read of `n` bytes, `stop()` at the end or on close."""

    def __init__(self, abort: Callable[[], None], budget: BodyBudget) -> None:
        if type(budget) is not BodyBudget:
            raise OutboundGuardError("body must be a BodyBudget")
        self._budget = budget
        self._abort = abort
        self._started = time.monotonic()
        self._read = 0
        self._samples: deque[tuple[float, int]] = deque([(self._started, 0)])
        self._lock = threading.Lock()
        self._done = False
        self._expired = False
        self._timer = threading.Timer(budget.total_s, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._done:
                return
            self._expired = True
        self._abort()

    @property
    def expired(self) -> bool:
        return self._expired

    def check(self, n: int) -> None:
        """After a read of `n` bytes (0 at the end of the body): raises `BodyTooSlowError`
        when the budget is spent or the rate is under the floor."""
        if self._expired:
            raise BodyTooSlowError("the response body exceeded its time budget")
        now = time.monotonic()
        if now - self._started >= self._budget.total_s:
            self.stop()
            self._abort()
            raise BodyTooSlowError("the response body exceeded its time budget")
        if n <= 0:
            return
        self._read += n
        rate = self._budget.min_rate_bps
        if rate is None:
            return
        window = self._budget.window_s
        self._samples.append((now, self._read))
        cutoff = now - window
        while len(self._samples) >= 2 and self._samples[1][0] <= cutoff:
            self._samples.popleft()
        if now - self._started >= window and self._read - self._samples[0][1] < rate * window:
            self.stop()
            self._abort()
            raise BodyTooSlowError(
                f"the response body arrived below the floor of {rate} bytes/s over {window:g} s"
            )

    def stop(self) -> None:
        with self._lock:
            self._done = True
        self._timer.cancel()


class _DeadlineWatchdog:
    """The header-phase `deadline` timer for one connection: on expiry it marks the
    connection expired before aborting it, so either the abort sees the socket or the
    connection's own post-connect check sees the mark."""

    def __init__(self, conn: HTTPConnection, seconds: float) -> None:
        self._conn = conn
        self._lock = threading.Lock()
        self._done = False
        self._expired = False
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            if self._done:
                return
            self._expired = True
        event = getattr(self._conn, "_deadline_expired", None)
        if event is not None:
            event.set()
        _abort_connection(self._conn)

    def finish(self) -> bool:
        """Stops the timer; True when it had already fired."""
        with self._lock:
            self._done = True
            expired = self._expired
        self._timer.cancel()
        return expired


def _keep_socket(conn: HTTPConnection) -> None:
    """Keeps a reference to the connection's socket once the request is sent, so a body
    watchdog can still shut it down after http.client hands the socket to the response."""
    conn._sovra_sock = conn.sock  # type: ignore[attr-defined]


def _abort_connection(conn: HTTPConnection) -> None:
    """Unblocks a thread that is reading from `conn` right now: `shutdown`
    wakes a blocked `recv` (a bare `close` from another thread does not),
    then the descriptors are released. Never raises. After the response arrives
    http.client drops `conn.sock` (the response owns the socket from then on), so the
    socket kept at request time (`_keep_socket`) is used then (FTF-H012-P3-F1)."""
    sock = getattr(conn, "sock", None) or getattr(conn, "_sovra_sock", None)
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _build_connection(
    scheme: str, hostname: str, pinned_ip: str, port: int, timeout: float
) -> HTTPConnection:
    if scheme == "https":
        context = ssl.create_default_context()
        return _PinnedHTTPSConnection(hostname, pinned_ip, port, timeout, context)
    if scheme == "http":
        return _PinnedHTTPConnection(hostname, pinned_ip, port, timeout)
    raise OutboundPolicyError(f"scheme {scheme!r} has no guarded transport")


def _prepare_pinned_connection(
    url: str, policy: ConnectionPolicy, timeout: float
) -> tuple[HTTPConnection, str, str]:
    """The validate-then-pin path shared by `guarded_fetch` and
    `guarded_stream_fetch`: structural validation, DNS resolution (or IP
    literal normalization) with every candidate address checked against
    `policy`, then a connection dialed to the exact one address that was
    actually validated (never a later, separate lookup). Returns the open,
    not-yet-requested connection plus the request path and hostname.
    """
    parsed = validate_url_shape(url, policy)
    hostname = parsed.hostname
    if hostname is None:  # pragma: no cover -- validate_url_shape already refused this
        raise OutboundPolicyError("url has no host")
    scheme = parsed.scheme.lower()
    port = parsed.port or default_port_for_scheme(scheme)
    if port is None:  # pragma: no cover -- validate_url_shape already refused this
        raise OutboundPolicyError(f"cannot determine a port for scheme {scheme!r}")

    literal = normalize_host_literal(hostname)
    if literal is not None:
        validate_resolved_address(hostname, literal, policy)
        pinned_ip = str(literal)
    else:
        resolved = resolve_and_validate(hostname, port, policy)
        pinned_ip = resolved[0][1]

    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn = _build_connection(scheme, hostname, pinned_ip, port, timeout)
    return conn, path, hostname


@dataclass
class GuardedStreamResponse:
    """An open, guarded connection whose response body has *not* been read
    yet -- for a real server-sent-events stream, which must never be
    buffered whole into memory the way `GuardedResponse.body` is. Status
    and headers are already available (the response line and header block
    have been read); the body is read incrementally via `read_chunk`.

    Always used as a context manager (or with an explicit `close()` in a
    `finally`): `close()` is the only thing that actually releases the
    real underlying socket, and it is idempotent so a caller cancelling
    mid-stream can call it without first checking whether the stream
    already ended on its own.
    """

    status: int
    headers: dict[str, str]
    final_url: str
    _connection: HTTPConnection
    _response: HTTPResponse
    _closed: bool = False
    # FTF-H012-P3-F1: the body's time budget (and rate floor), checked on every read.
    _meter: BodyMeter | None = None

    def read_chunk(self, size: int = 4096) -> bytes:
        """Reads up to `size` bytes of the real response body, returning
        as soon as any data is available rather than waiting to fill
        `size` -- genuinely incremental, for a real server-sent-events
        stream where a caller must see each delta as it arrives, not once
        enough bytes have accumulated. Uses `read1`, not `read`: the
        latter is `io.BufferedReader`'s ordinary "read exactly `size`
        bytes, issuing as many underlying socket reads as it takes, or
        until EOF" behavior, which would silently defeat streaming for any
        response smaller than `size` by blocking until the connection
        closes. Returns `b""` at genuine stream end (or if already
        closed) -- never blocks past the connection's own configured
        timeout."""
        if self._closed:
            return b""
        meter = self._meter
        try:
            data = self._response.read1(size)
        except OSError:
            if meter is not None and meter.expired:
                raise BodyTooSlowError("the response body exceeded its time budget") from None
            raise
        if meter is not None:
            # A read the watchdog cut short is never a quiet end of the body.
            if meter.expired:
                raise BodyTooSlowError("the response body exceeded its time budget")
            meter.check(len(data))
            if not data:
                meter.stop()
        return data

    def close(self) -> None:
        """Closes the real underlying connection now, regardless of
        whether the body was fully read -- this is what makes caller
        cancellation release the socket immediately rather than leaking
        it until the server eventually times out. Idempotent."""
        if self._closed:
            return
        self._closed = True
        if self._meter is not None:
            self._meter.stop()
        self._connection.close()

    def __enter__(self) -> GuardedStreamResponse:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()


def guarded_stream_fetch(
    url: str,
    policy: ConnectionPolicy,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = STREAM_BODY,
) -> GuardedStreamResponse:
    """As `guarded_fetch`, but returns the response open for incremental
    reads instead of buffering the whole body -- for a real chunked
    server-sent-events stream. Uses the identical validate-then-pin
    connection path (`_prepare_pinned_connection`); the only difference is
    that the body is left unread here.

    Redirects are never followed here (unlike `guarded_fetch`): by the
    time a 3xx could be distinguished from a 200 for a streamed body, a
    caller may already be reading it, so silently reconnecting elsewhere
    would discard real, possibly non-empty state. No caller of this
    function targets a redirectable endpoint.

    `timeout` bounds each individual socket operation, so a server that
    drips one byte per interval could hold the call open indefinitely.
    `deadline` (seconds on the monotonic clock from entry, default
    HEADER_DEADLINE_S; `None` is refused) is one total budget for connect + TLS +
    status line + headers: when it expires the connection is shut down and
    `GuardDeadlineError` is raised. `body_budget` bounds the body the caller then
    reads via `read_chunk` (FTF-H012-P3-F1): STREAM_BODY by default; a caller
    streaming a large body passes its own, with a rate floor.
    """
    deadline = _check_seconds(deadline, "deadline")
    if type(body_budget) is not BodyBudget:
        raise OutboundGuardError("body_budget must be a BodyBudget")
    started = time.monotonic()
    conn, path, hostname = _prepare_pinned_connection(url, policy, timeout)
    request_headers = dict(headers or {})
    request_headers.setdefault("Connection", "close")

    remaining = deadline - (time.monotonic() - started)
    if remaining <= 0:
        # Spent before any socket: a failed call, with no request sent.
        conn.close()
        raise OutboundGuardError(f"connection to {hostname!r} exceeded the call deadline")
    conn.timeout = min(timeout, remaining)
    watchdog = _DeadlineWatchdog(conn, remaining)
    try:
        conn.request(method, path, body=body, headers=request_headers)
        _keep_socket(conn)
        response: HTTPResponse = conn.getresponse()
    except BaseException as exc:
        fired = watchdog.finish()
        if fired:
            conn.close()
            raise header_deadline_error(hostname) from None
        if isinstance(exc, OSError):
            conn.close()
            raise OutboundGuardError(f"connection to {hostname!r} failed: {exc}") from exc
        raise
    if watchdog.finish():
        conn.close()
        raise header_deadline_error(hostname)
    # The body's per-read timeout is the caller's own `timeout` again, not the remainder.
    kept = getattr(conn, "_sovra_sock", None)
    if kept is not None:
        kept.settimeout(timeout)

    return GuardedStreamResponse(
        status=response.status,
        headers=dict(response.getheaders()),
        final_url=url,
        _connection=conn,
        _response=response,
        _meter=BodyMeter(lambda: _abort_connection(conn), body_budget),
    )


def guarded_fetch(
    url: str,
    policy: ConnectionPolicy,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    max_bytes: int | None = None,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = FETCH_BODY,
    _redirect_count: int = 0,
) -> GuardedResponse:
    """Validates `url` against `policy`, resolves and validates its real
    destination address, connects pinned to that exact address, and
    issues `method`. A 3xx response is returned as-is unless
    `policy.allow_redirects` -- in which case the redirect target is
    revalidated and redialed from scratch (never trusted from the
    original connection), bounded by `policy.max_redirects`. With `max_bytes`, at most
    that many body bytes are accepted (`ResponseTooLargeError` otherwise).

    Time (FTF-H012-P3-F1): `deadline` bounds connect + TLS + status line + headers and
    `body_budget` the body (FETCH_BODY by default, so one exchange takes at most
    HEADER_DEADLINE_S + FETCH_BODY_S); either one spent is `GuardDeadlineError`. A caller
    that fetches a large body whole passes its own budget, with a rate floor.
    """
    deadline = _check_seconds(deadline, "deadline")
    if type(body_budget) is not BodyBudget:
        raise OutboundGuardError("body_budget must be a BodyBudget")
    if body_budget.min_rate_bps is not None:
        raise OutboundGuardError("a non-stream fetch takes a total only (size it from the body)")
    started = time.monotonic()
    check_max_bytes(max_bytes)
    conn, path, hostname = _prepare_pinned_connection(url, policy, timeout)
    request_headers = dict(headers or {})
    request_headers.setdefault("Connection", "close")

    meter: BodyMeter | None = None
    try:
        remaining = deadline - (time.monotonic() - started)
        if remaining <= 0:
            # Spent before any socket: a failed call, with no request sent.
            raise OutboundGuardError(f"connection to {hostname!r} exceeded the call deadline")
        conn.timeout = min(timeout, remaining)
        watchdog = _DeadlineWatchdog(conn, remaining)
        try:
            conn.request(method, path, body=body, headers=request_headers)
            _keep_socket(conn)
            response: HTTPResponse = conn.getresponse()
        except (OSError, HTTPException) as exc:
            if watchdog.finish():
                raise header_deadline_error(hostname) from None
            if isinstance(exc, HTTPException):
                raise
            raise OutboundGuardError(f"connection to {hostname!r} failed: {exc}") from exc
        if watchdog.finish():
            raise header_deadline_error(hostname)
        kept = getattr(conn, "_sovra_sock", None)
        if kept is not None:
            kept.settimeout(timeout)
        status = response.status
        response_headers = dict(response.getheaders())
        location = response.getheader("Location")
        # The body's total: the meter's watchdog shuts the socket down when it is spent, so
        # the read below returns; a body it cut is never a complete one.
        meter = BodyMeter(lambda: _abort_connection(conn), body_budget)
        try:
            raw_body = read_capped(response.read, max_bytes, lambda: response.length)
        except (OSError, HTTPException) as exc:
            if meter.expired:
                raise BodyTooSlowError("the response body exceeded its time budget") from None
            if isinstance(exc, OSError):
                raise OutboundGuardError(f"connection to {hostname!r} failed: {exc}") from exc
            raise
        if meter.expired:
            raise BodyTooSlowError("the response body exceeded its time budget")
    finally:
        if meter is not None:
            meter.stop()
        conn.close()

    if status in _REDIRECT_STATUSES and location:
        if not policy.allow_redirects:
            return GuardedResponse(
                status=status, headers=response_headers, body=raw_body, final_url=url
            )
        if _redirect_count >= policy.max_redirects:
            raise OutboundPolicyError(
                f"redirect limit ({policy.max_redirects}) exceeded following "
                f"{url!r} -> {location!r}"
            )
        next_url = urljoin(url, location)
        return guarded_fetch(
            next_url,
            policy,
            method=method,
            headers=headers,
            body=body,
            timeout=timeout,
            max_bytes=max_bytes,
            deadline=deadline,
            body_budget=body_budget,
            _redirect_count=_redirect_count + 1,
        )

    return GuardedResponse(status=status, headers=response_headers, body=raw_body, final_url=url)
