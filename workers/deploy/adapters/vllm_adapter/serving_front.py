"""FTF-1003-P3 -- the controller's bounded serving front (Section 36; Control-plane ruling
2026-12-02: a Factory-owned front inside the controller, the engine on loopback).

The pinned engine bounds context, concurrency and its waiting queue itself (compiled flags). What it
cannot bound -- request bytes, the output-token cap, response duration, client disconnect -- this
front holds, and it is the only listener on the declared serving address. Standard library only; it
is a relay with an allow-list, not a second server product.

  * allow-list: exactly POST /v1/chat/completions, GET /v1/models, GET /health/live and
    GET /health/ready. Any other path is a typed 404 and any other method on an allowed path a
    typed 405, answered here and never forwarded -- engine administration, runtime adapter loading,
    metrics, docs and tokenizer endpoints are unreachable from the serving address.
  * request bytes: Content-Length is required (chunked bodies are refused, 411) and a body
    declared above the bound is refused (413) before a byte of it is read.
  * output tokens: `max_tokens` / `max_completion_tokens` above the cap (or not a positive integer)
    is a typed 400; when both are absent the cap is injected as `max_tokens`.
  * duration: one deadline per request from the first byte read; past it both connections are
    closed (a typed 504 when nothing was relayed yet).
  * disconnect: the client socket is watched while relaying; a closed client closes the upstream
    connection at once (the engine aborts the request on that close).
  * streaming: bytes are relayed as they arrive, never buffered whole.
  * zero retries; the client's Authorization header is passed to the engine, which checks it; the
    key is never read, logged or put in an event.
  * every refusal answers `{"error": {"code": <closed code>}}` and emits one content-free event.

Throughput model: at most `max_in_flight` (the compiled `max_num_queued_reqs`, which is at least
`max_num_seqs`) relayed requests at once -- one thread each -- plus `HEALTH_SLOTS` for health and
refusals; a connection beyond that is answered 503 `front_saturated` on the accepting thread and
closed. Threads are therefore bounded by concurrency + queue + a small constant.

Fail closed: the listener lives in the controller process; when that process ends the kernel
closes the port and the serving address refuses connections.

Limits (Control-plane ruling, FTF-1003-P3 certification):
  * /health/live and /health/ready are unauthenticated by design: an orchestrator's probe carries
    no key, and the answer is a status and the deployment id only.
  * An unauthenticated client that reaches the private serving address can hold all
    `max_in_flight` + `HEALTH_SLOTS` slots with slow connections for up to the read budget. Ingress
    to the serving address must therefore be restricted by network policy to the declared clients
    (BYOC serving does this with its ingress policy, FTF-1003-P4).
  * The bounds hold at this front only: a local process on the host that holds the key can reach
    the engine directly on loopback.
"""

from __future__ import annotations

import ipaddress
import json
import re
import select
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final

# The engine listens on loopback only; the front is the only listener on the serving address.
# A plain literal: the FTF-1804 data-flow map proves the front's loopback destination from it.
ENGINE_HOST = "127.0.0.1"
HEALTH_SLOTS: Final = 4


def loopback_target(host: str, port: object) -> bool:
    """The relay's only destination: a literal loopback address (127.0.0.0/8, or exactly ::1 -- not
    an IPv4-mapped form) and a plain port number. Nothing is resolved: a hostname (even
    "localhost") or any other address is refused before a socket exists."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    exact = (address.version == 4 and address.is_loopback) or address == ipaddress.ip_address("::1")
    return exact and type(port) is int and 0 < port < 65536


HEADER_TIMEOUT_S: Final = 10.0
_POLL_S: Final = 0.05
_CHUNK: Final = 65536
_CHAT: Final = "/v1/chat/completions"
_MODELS: Final = "/v1/models"
# path -> (its one method, the canonical path sent upstream, the health answer it serves or None)
_ROUTES: Final[Mapping[str, tuple[str, str, str | None]]] = {
    _CHAT: ("POST", _CHAT, None),
    _MODELS: ("GET", _MODELS, None),
    "/health/live": ("GET", "/health/live", "live"),
    "/health/ready": ("GET", "/health/ready", "ready"),
}
ALLOWED: Final[Mapping[str, str]] = {path: route[0] for path, route in _ROUTES.items()}
_TOKEN_KEYS: Final = ("max_tokens", "max_completion_tokens")
_MULTIPLIER_KEYS: Final = ("n", "best_of")
_LENGTH: Final = re.compile(r"[0-9]{1,10}")
# a header value forwarded to the engine: visible ASCII and spaces only (no CTL, no obs-fold)
_HEADER_VALUE: Final = re.compile(r"[\x20-\x7e]{1,4096}")
_REASONS: Final[Mapping[int, str]] = {
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    411: "Length Required",
    414: "URI Too Long",
    413: "Content Too Large",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


@dataclass(frozen=True)
class FrontLimits:
    max_request_bytes: int
    max_output_tokens: int
    max_response_s: float
    max_in_flight: int


def typed_error(status: int, code: str) -> bytes:
    body = json.dumps({"error": {"code": code}}, sort_keys=True).encode()
    head = (
        f"HTTP/1.1 {status} {_REASONS[status]}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    )
    return head.encode("ascii") + body


class _Refused(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code


def bounded_body(raw: bytes, cap: int) -> bytes:
    """The chat request with its output tokens inside the cap (the cap injected when absent)."""
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: a body nested past the parser's depth
        raise _Refused(400, "request_not_json") from None
    if type(document) is not dict:
        raise _Refused(400, "request_not_an_object")
    # the request's own keys, matched exactly (an upper-case variant is not a token bound)
    given = [value for key, value in document.items() if key in _TOKEN_KEYS]
    for value in given:
        if type(value) is not int or value < 1:
            raise _Refused(400, "output_tokens_invalid")
        if value > cap:
            raise _Refused(400, "output_tokens_above_cap")
    if not given:
        document["max_tokens"] = cap
    for key, value in document.items():
        # one completion per request: n or best_of above 1 would multiply the output cap (the
        # request's own keys, matched exactly)
        if key in _MULTIPLIER_KEYS and value not in (None, 1):
            raise _Refused(400, "sampling_multiplier_refused")
    return json.dumps(document).encode()


class ServingFront:
    """The bounded front on the declared serving address, relaying to the engine on loopback."""

    def __init__(
        self,
        *,
        bind_host: str,
        port: int,
        engine_port: int,
        limits: FrontLimits,
        health: Callable[[str], tuple[int, bytes]],
        event: Callable[[str, str], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not loopback_target(ENGINE_HOST, engine_port):
            raise ValueError("engine_target_not_loopback")
        self._engine_port = engine_port
        self._limits = limits
        self._health = health
        self._event = event
        self._clock = clock
        self._relays = threading.BoundedSemaphore(limits.max_in_flight)
        self._slots = threading.BoundedSemaphore(limits.max_in_flight + HEALTH_SLOTS)
        self._server = _Server((bind_host, port), _handler(self), self)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        # a short poll: close() (socketserver.shutdown) returns within one poll, not 0.5 s
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": _POLL_S}, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # -- one request -----------------------------------------------------------------------------

    def refuse(self, connection: socket.socket, status: int, code: str) -> None:
        self._event("warning", code)
        try:
            connection.sendall(typed_error(status, code))
        except OSError:
            return

    def serve(self, handler: BaseHTTPRequestHandler) -> None:
        # the request's own path is read exactly once, for the allow-list lookup; everything after
        # it uses the route's canonical values
        route = _ROUTES.get(handler.path)
        connection: socket.socket = handler.connection
        if route is None:
            return self.refuse(connection, 404, "path_not_allowed")
        allowed_method, path, health = route
        method = handler.command
        if method != allowed_method:
            return self.refuse(connection, 405, "method_not_allowed")
        if health is not None:
            _request_read(handler)
            status, body = self._health(health)
            head = f"HTTP/1.1 {status} {'OK' if status == 200 else 'Service Unavailable'}\r\n"
            head += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            head += "Connection: close\r\n\r\n"
            connection.sendall(head.encode("ascii") + body)
            return None
        if not self._relays.acquire(blocking=False):
            return self.refuse(connection, 503, "front_queue_full")
        try:
            self._relay(handler, path, method, connection)
        finally:
            self._relays.release()
        return None

    # -- the request-read deadline ---------------------------------------------------------------

    def read_budget(self) -> float:
        """How long a client may take to send its whole request (headers and body)."""
        return min(HEADER_TIMEOUT_S, self._limits.max_response_s)

    def deadline_from(self, began: float) -> float:
        """One deadline per request, from the moment its connection was accepted."""
        return began + self._limits.max_response_s

    def read_timed_out(self, connection: socket.socket) -> None:
        """The watchdog: a request still not fully read stops being read (slow headers or body);
        the read side closes, so the front can still answer a typed refusal and close."""
        self._event("warning", "request_read_timeout")
        try:
            connection.shutdown(socket.SHUT_RD)
        except OSError:
            return

    def _relay(
        self,
        handler: BaseHTTPRequestHandler,
        path: str,
        method: str,
        connection: socket.socket,
    ) -> None:
        deadline = self.deadline_from(getattr(handler, "began", self._clock()))
        body = b""
        if method == "POST":
            try:
                body = self._read_body(handler)
            except _Refused as refused:
                return self.refuse(connection, refused.status, refused.code)
        _request_read(handler)
        head = [f"{method} {path} HTTP/1.1", f"Host: {ENGINE_HOST}:{self._engine_port}"]
        authorization = handler.headers.get("Authorization")
        if authorization is not None:
            if len(
                handler.headers.get_all("Authorization") or []
            ) != 1 or not _HEADER_VALUE.fullmatch(authorization):
                return self.refuse(connection, 400, "authorization_malformed")
            head.append(f"Authorization: {authorization}")
        if method == "POST":
            head += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
        head += ["Connection: close", "", ""]
        request = "\r\n".join(head).encode("latin-1") + body
        # the destination is the controller's own engine and nothing a request, a header, an
        # answer or tenant configuration can set; checked again here, before any socket
        if not loopback_target(ENGINE_HOST, self._engine_port):
            return self.refuse(connection, 500, "engine_target_not_loopback")
        try:
            upstream = socket.create_connection(
                (ENGINE_HOST, self._engine_port), timeout=self._remaining(deadline)
            )
        except OSError:
            return self.refuse(connection, 502, "engine_unreachable")
        with upstream:
            try:
                upstream.sendall(request)
            except OSError:
                return self.refuse(connection, 502, "engine_unreachable")
            self._pump(connection, upstream, deadline)
        return None

    def _read_body(self, handler: BaseHTTPRequestHandler) -> bytes:
        if handler.headers.get("Transfer-Encoding") is not None:
            raise _Refused(411, "content_length_required")
        declared = handler.headers.get("Content-Length")
        if declared is None or not _LENGTH.fullmatch(declared):
            # ASCII digits only: str.isdigit() also accepts '²', which int() then refuses
            raise _Refused(411, "content_length_required")
        length = int(declared)
        if length > self._limits.max_request_bytes:
            raise _Refused(413, "request_too_large")
        try:
            raw = handler.rfile.read(length)
        except OSError:  # the request-read deadline closes a body that never arrives
            raw = b""
        if len(raw) != length:
            raise _Refused(400, "request_incomplete")
        return bounded_body(raw, self._limits.max_output_tokens)

    def _remaining(self, deadline: float) -> float:
        return max(deadline - self._clock(), 0.001)

    def _pump(self, client: socket.socket, upstream: socket.socket, deadline: float) -> None:
        """Relay the engine's answer as it arrives; close both sides on disconnect or deadline."""
        relayed = False
        answer = _Answer()
        upstream.setblocking(False)
        while True:
            left = deadline - self._clock()
            if left <= 0:
                if relayed:
                    self._event("warning", "response_deadline_exceeded")
                else:
                    self.refuse(client, 504, "response_deadline_exceeded")
                return
            readable, _, _ = select.select([upstream, client], [], [], min(left, _POLL_S))
            if client in readable and _closed(client):
                self._event("info", "client_disconnected")
                return
            if upstream in readable:
                try:
                    chunk = upstream.recv(_CHUNK)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    if not relayed:
                        self.refuse(client, 502, "engine_closed")
                    return
                try:
                    # a client that stops reading is bounded by the same deadline
                    client.settimeout(max(deadline - self._clock(), 0.001))
                    client.sendall(chunk)
                except TimeoutError:
                    self._event("warning", "response_deadline_exceeded")
                    return
                except OSError:
                    self._event("info", "client_disconnected")
                    return
                relayed = True
                if answer.complete_after(chunk):
                    return


class _Answer:
    """Tracks the engine's response head so a Content-Length answer is known complete at its last
    byte (the relay then ends at once, and a client closing after it is not a disconnect). The head
    is looked for in the first `_CHUNK` bytes only; a longer head, a chunked answer or one with no
    declared length is relayed until the engine closes (or the deadline)."""

    def __init__(self) -> None:
        self._head = b""
        self._head_done = False
        self._expected: int | None = None
        self._seen = 0

    def complete_after(self, chunk: bytes) -> bool:
        self._seen += len(chunk)
        if not self._head_done:
            self._head = (self._head + chunk)[:_CHUNK]
            head, blank, _ = self._head.partition(b"\r\n\r\n")
            if blank:
                self._head_done, self._head = True, b""
                self._expected = _content_end(head, len(head) + len(blank))
        return self._expected is not None and self._seen >= self._expected


def _content_end(head: bytes, body_start: int) -> int | None:
    """head + Content-Length, or None when the length is not declared or the answer is chunked
    (Transfer-Encoding overrides Content-Length, RFC 9112 6.3): streamed to the close."""
    fields = {
        # a field name carries no whitespace (RFC 9112 5.1): a line that starts with it is an
        # obsolete continuation, never a field of its own, so names are not stripped
        name.lower(): value.strip()
        for name, _, value in (line.partition(b":") for line in head.split(b"\r\n")[1:])
    }
    length = fields.get(b"content-length", b"")
    if b"transfer-encoding" in fields or not length.isdigit():
        return None
    return body_start + int(length)


def _request_read(handler: BaseHTTPRequestHandler) -> None:
    watchdog = getattr(handler, "watchdog", None)
    if watchdog is not None:
        watchdog.cancel()


def _closed(client: socket.socket) -> bool:
    """True when the client closed its side; any extra bytes it sends are discarded."""
    try:
        data = client.recv(_CHUNK, socket.MSG_DONTWAIT)
    except BlockingIOError:
        return False
    except OSError:
        return True
    return data == b""


_silent: Final = lambda *_args: None  # noqa: E731 -- http.server's log hook, silenced


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: Any, front: ServingFront) -> None:
        self.front = front
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        # the thread bound: past every slot a connection is answered here and closed
        if not self.front._slots.acquire(blocking=False):
            self.front._event("warning", "front_saturated")
            try:
                request.settimeout(0.5)
                request.sendall(typed_error(503, "front_saturated"))
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.front._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # never a traceback on the CLI's event stream: one content-free event
        self.front._event("error", "front_internal_error")


def _handler(front: ServingFront) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = HEADER_TIMEOUT_S

        def setup(self) -> None:
            super().setup()
            self.began = front._clock()
            self.watchdog = threading.Timer(
                front.read_budget(), front.read_timed_out, args=(self.connection,)
            )
            self.watchdog.daemon = True
            self.watchdog.start()

        def finish(self) -> None:
            self.watchdog.cancel()
            super().finish()

        def handle_one_request(self) -> None:
            # every method reaches the allow-list (http.server would answer an unknown one 501)
            try:
                self.raw_requestline = self.rfile.readline(65537)
            except OSError:
                self.close_connection = True
                return
            self.close_connection = True
            if len(self.raw_requestline) > 65536:
                # a request line over the bound is refused, typed (an empty one -- the client
                # closed -- is no request: parse_request below declines it without an answer)
                front.refuse(self.connection, 414, "request_line_too_long")
                return
            parsed = self.parse_request()
            # one request per connection: parse_request reopens keep-alive for HTTP/1.1
            self.close_connection = True
            if not parsed:
                return
            try:
                front.serve(self)
            except Exception:  # noqa: BLE001 -- any fault is a typed refusal, never a traceback
                front.refuse(self.connection, 500, "front_internal_error")

        def send_error(
            self, code: int, message: str | None = None, explain: str | None = None
        ) -> None:
            # a request http.server cannot parse: a typed 400, never its HTML error page
            front.refuse(self.connection, 400, "request_malformed")

        # no access log: request lines never reach stderr (the CLI's event stream)
        log_message = _silent

    return Handler
