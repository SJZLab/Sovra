#!/usr/bin/env python3
"""FTF-H027-P4a -- the streamed private data path goes through the declared boundary.

`open_boundary_stream` (packages/security/privacy_boundary.py) and the FTF-R017
storage client routed through it. No DB. Real loopback sockets: a small HTTP
listener that answers like an S3 endpoint (Range, ETag, error XML) stands in for
SeaweedFS here. The real SeaweedFS proof runs in the storage-semantics and
direct-upload integration jobs with SOVRA_PRIVATE_BOUNDARY set.

Criterion ids:
  FTF-H027-P4-S  open_boundary_stream: same admission as boundary_fetch, then a stream
  FTF-H027-P4-C  S3Client: every request through the boundary when one is configured
  FTF-H027-P4-R  runtime boundary: SOVRA_PRIVATE_BOUNDARY loaded once, fail closed when set
  FTF-H027-P4-FAULT  each guard mutated in the real modules turns this suite RED

Run: uv run python3 tests/tasks/test_ftf_h027_p4a.py
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security.privacy_boundary import (  # noqa: E402
    BOUNDARY_SURFACES,
    BoundaryTransportError,
    InvalidBoundaryManifestError,
    InvalidBoundaryRequestError,
    RawTelemetryRefusedError,
    boundary_profiles,
    open_boundary_stream,
    parse_private_boundary,
)
from packages.security.security_profile_enforcement import RouteBlockedByProfileError  # noqa: E402

from app.services.storage_semantics_client import (  # noqa: E402
    S3Client,
    S3Credentials,
    S3Endpoint,
    S3Error,
    S3ObjectChanged,
)

FAILURES: list[str] = []
# `scripts/mutation_gate.py` edits the real modules in place and re-runs this file once per
# mutant; the self-injected faults below would race that and only repeat its work, so they
# step aside there (the FTF-0616-F1 / FTF-0617 precedent).
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _code_of(fn: Any, *args: Any, **kwargs: Any) -> str | None:
    try:
        result = fn(*args, **kwargs)
        if hasattr(result, "__next__"):
            list(result)
    except Exception as exc:  # noqa: BLE001 -- the class/code is what is asserted
        return getattr(type(exc), "code", type(exc).__name__)
    return None


OBJECT = bytes(range(256)) * (3 * 4096 + 7)  # ~3 MiB, over the 1 MiB fetch cap


class _S3State:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.etag = '"etag-1"'
        self.mode = "ok"


def _s3_server(host: str) -> tuple[ThreadingHTTPServer, _S3State]:
    state = _S3State()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            state.requests.append((self.command, self.path, dict(self.headers.items())))
            if state.mode == "redirect":
                self._send(302, b"", {"Location": "http://127.0.0.2:9/elsewhere"})
                return
            if state.mode == "badchunk":
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"zz\r\nnot-a-chunk\r\n")
                self.close_connection = True
                return
            if "/empty" in self.path and self.headers.get("Range"):
                self._send(416, b"", {"Content-Range": "bytes */0"})
                return
            if "/badrange" in self.path and self.headers.get("Range"):
                self._send(416, b"", {"Content-Range": "bytes */5"})
                return
            if "/plain200" in self.path:
                self._send(200, OBJECT[:100], {"ETag": state.etag})
                return
            if "/noetag" in self.path:
                self._send(206, OBJECT[:100], {"Content-Range": f"bytes 0-99/{len(OBJECT)}"})
                return
            if "/wrongstart" in self.path:
                self._send(
                    206,
                    OBJECT[:100],
                    {"Content-Range": f"bytes 5-104/{len(OBJECT)}", "ETag": state.etag},
                )
                return
            if "/short206" in self.path:
                self._send(
                    206, OBJECT[:10], {"Content-Range": "bytes 0-999/5000", "ETag": state.etag}
                )
                return
            if state.mode == "truncate":
                self.send_response(200)
                self.send_header("Content-Length", str(len(OBJECT)))
                self.end_headers()
                self.wfile.write(OBJECT[:1000])
                self.close_connection = True
                return
            if "/missing" in self.path:
                self._send(404, b"<Error><Code>NoSuchKey</Code><Message>gone</Message></Error>")
                return
            rng = self.headers.get("Range")
            if rng:
                if state.mode != "ignore_ifmatch" and self.headers.get("If-Match") not in (
                    None,
                    state.etag,
                ):
                    self._send(412, b"")
                    return
                first, last = (int(x) for x in rng.removeprefix("bytes=").split("-"))
                size = len(OBJECT) + (1 if state.mode == "grow" and first > 0 else 0)
                last = min(last, len(OBJECT) - 1)
                self._send(
                    206,
                    OBJECT[first : last + 1],
                    {"Content-Range": f"bytes {first}-{last}/{size}", "ETag": state.etag},
                )
                return
            self._send(200, OBJECT if self.command == "GET" else b"", {"ETag": state.etag})

        do_GET = _handle  # noqa: N815
        do_PUT = _handle  # noqa: N815
        do_POST = _handle  # noqa: N815
        do_DELETE = _handle  # noqa: N815
        do_HEAD = _handle  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host, 0), Handler)
    server.handle_error = lambda *_a: None  # type: ignore[method-assign]  # client closed early
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state


S3_A, STATE_A = _s3_server("127.0.0.1")
S3_X, STATE_X = _s3_server("127.0.0.2")
PORT_A = S3_A.server_address[1]
PORT_X = S3_X.server_address[1]


def _boundary(profile: str = "zero_egress") -> Any:
    surfaces: dict[str, list] = {s: [] for s in BOUNDARY_SURFACES}
    ep = {
        "name": "object-store",
        "scheme": "http",
        "host": "127.0.0.1",
        "port": PORT_A,
        "network": "127.0.0.1/32",
    }
    surfaces["data"] = [ep]
    surfaces["registry"] = [ep]
    surfaces["telemetry"] = []
    return parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4a-test",
            "profile": profile,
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


BOUNDARY = _boundary()
PROFILES = boundary_profiles(BOUNDARY)
CREDS = S3Credentials("AKIAEXAMPLE", "secret-example")


def test_stream() -> None:
    url = f"http://127.0.0.1:{PORT_A}/bucket/obj"
    before = len(STATE_A.requests)
    with open_boundary_stream(BOUNDARY, "data", url, **PROFILES) as stream:
        chunks = []
        while chunk := stream.read(65536):
            chunks.append(chunk)
        check(
            "FTF-H027-P4-S",
            "a 3 MiB body streams through (the 1 MiB fetch cap does not apply)",
            b"".join(chunks) == OBJECT and stream.status == 200,
        )
        check(
            "FTF-H027-P4-S",
            "the stream records surface, endpoint and decision",
            stream.surface == "data"
            and stream.endpoint_name == "object-store"
            and stream.decision.allowed
            and stream.decision.effective_profile == "zero_egress",
        )
        check(
            "FTF-H027-P4-S",
            "headers are case-insensitive",
            stream.headers.get("etag") == '"etag-1"',
        )
    check(
        "FTF-H027-P4-S",
        "the declared endpoint really received exactly one request",
        len(STATE_A.requests) == before + 1,
    )
    for method in ("HEAD", "PUT", "POST", "DELETE"):
        with open_boundary_stream(
            BOUNDARY,
            "data",
            url,
            method=method,
            body=b"x" * 2_000_000 if method == "PUT" else None,
            **PROFILES,
        ) as s:
            s.read()
        check(
            "FTF-H027-P4-S",
            f"{method} is a permitted stream method",
            STATE_A.requests[-1][0] == method,
        )
    check(
        "FTF-H027-P4-S",
        "a request body over 1 MiB is allowed on the stream path",
        any(r[0] == "PUT" for r in STATE_A.requests),
    )
    x_before = len(STATE_X.requests)
    for u, surface, why, code in (
        (
            f"http://127.0.0.2:{PORT_X}/bucket/obj",
            "data",
            "undeclared host",
            RouteBlockedByProfileError.code,
        ),
        (url, "judge", "declared endpoint on another surface", RouteBlockedByProfileError.code),
        (url, "telemetry", "raw stream to telemetry", RawTelemetryRefusedError.code),
        ("http://169.254.169.254:80/latest", "data", "metadata", RouteBlockedByProfileError.code),
    ):
        check(
            "FTF-H027-P4-S",
            f"refused before any socket: {why}",
            _code_of(open_boundary_stream, BOUNDARY, surface, u, **PROFILES) == code,
        )
    check(
        "FTF-H027-P4-S",
        "no refused stream reached the undeclared listener",
        len(STATE_X.requests) == x_before,
    )
    for kwargs, why in (
        ({"method": "PATCH"}, "PATCH"),
        ({"method": "get"}, "lowercase method"),
        ({"body": "text"}, "non-bytes body"),
        ({"headers": {"Host": "evil"}}, "caller Host header"),
        ({"timeout": 61}, "timeout over 60 s"),
    ):
        check(
            "FTF-H027-P4-S",
            f"invalid stream request refused: {why}",
            _code_of(open_boundary_stream, BOUNDARY, "data", url, **{**PROFILES, **kwargs})
            == InvalidBoundaryRequestError.code,
        )
    STATE_A.mode = "redirect"
    try:
        with open_boundary_stream(BOUNDARY, "data", url, **PROFILES) as s:
            status = s.status
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-S",
        "a redirect is returned as-is, never followed",
        status == 302 and len(STATE_X.requests) == x_before,
    )
    STATE_A.mode = "truncate"
    try:
        s = open_boundary_stream(BOUNDARY, "data", url, **PROFILES)
        exc = None
        try:
            while s.read(65536):
                pass
        except Exception as e:  # noqa: BLE001
            exc = e
        finally:
            s.close()
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-S",
        "a read that ends early is a coded transport failure, no cause chain",
        type(exc) is BoundaryTransportError and exc.__cause__ is None and exc.__suppress_context__,
    )
    STATE_A.mode = "truncate"
    try:
        s = open_boundary_stream(BOUNDARY, "data", url, **PROFILES)
        whole = None
        try:
            s.read()
        except Exception as e:  # noqa: BLE001
            whole = e
        finally:
            s.close()
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-S",
        "a whole-body read of a truncated answer is a coded failure",
        type(whole) is BoundaryTransportError and whole.__cause__ is None,
    )
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()
    surfaces: dict[str, list] = {s: [] for s in BOUNDARY_SURFACES}
    surfaces["data"] = [
        {
            "name": "dead",
            "scheme": "http",
            "host": "127.0.0.1",
            "port": dead_port,
            "network": "127.0.0.1/32",
        }
    ]
    dead_b = parse_private_boundary({**_raw_doc(), "surfaces": surfaces})
    check(
        "FTF-H027-P4-S",
        "a refused connection is a coded transport failure",
        _code_of(
            open_boundary_stream,
            dead_b,
            "data",
            f"http://127.0.0.1:{dead_port}/b",
            **boundary_profiles(dead_b),
        )
        == BoundaryTransportError.code,
    )
    prof = boundary_profiles(BOUNDARY)
    check(
        "FTF-H027-P4-S",
        "boundary_profiles is the boundary floor for all three",
        prof
        == {
            "organization_profile": "zero_egress",
            "project_profile": "zero_egress",
            "job_profile": "zero_egress",
        },
    )
    air = _boundary("air_gapped")
    check(
        "FTF-H027-P4-S",
        "boundary_profiles follows a stricter boundary",
        set(boundary_profiles(air).values()) == {"air_gapped"},
    )


def _raw_doc() -> dict:
    return {
        "schema_version": 1,
        "boundary_id": "p4a-dead",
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
    }


def test_client() -> None:
    client = S3Client(S3Endpoint("http", "127.0.0.1", PORT_A), CREDS, boundary=BOUNDARY)
    before = len(STATE_A.requests)
    body, _ = client.get_object("bucket", "obj")
    check(
        "FTF-H027-P4-C",
        "get_object returns the object through the boundary",
        body == OBJECT and len(STATE_A.requests) == before + 1,
    )
    _, path, headers = STATE_A.requests[-1]
    lower = {k.lower(): v for k, v in headers.items()}
    check(
        "FTF-H027-P4-C",
        "the request is SigV4-signed and carries the endpoint's Host",
        lower.get("host") == f"127.0.0.1:{PORT_A}"
        and lower.get("authorization", "").startswith("AWS4-HMAC-SHA256")
        and path == "/bucket/obj",
    )
    streamed = b"".join(client.stream_object("bucket", "obj", chunk_size=100_000))
    check(
        "FTF-H027-P4-C",
        "stream_object streams the whole object through the boundary",
        streamed == OBJECT,
    )
    windows = b"".join(
        client.stream_object_windows("bucket", "obj", window_bytes=1_000_000, chunk_size=250_000)
    )
    check(
        "FTF-H027-P4-C",
        "stream_object_windows reassembles Range windows through the boundary",
        windows == OBJECT and sum(1 for r in STATE_A.requests if r[2].get("Range")) >= 4,
    )
    gen = client.stream_object_windows("bucket", "obj", window_bytes=1_000_000)
    next(gen)
    STATE_A.etag = '"etag-2"'
    try:
        changed = _code_of(lambda: list(gen))
    finally:
        STATE_A.etag = '"etag-1"'
    check(
        "FTF-H027-P4-C",
        "a changed object between windows is S3ObjectChanged (412 path)",
        changed == S3ObjectChanged.__name__,
    )
    err = None
    try:
        client.get_object("bucket", "missing")
    except S3Error as exc:
        err = exc
    check(
        "FTF-H027-P4-C",
        "a 404 is an S3Error with the parsed code, as on the urllib path",
        err is not None and err.status_code == 404 and err.code == "NoSuchKey",
    )
    STATE_A.mode = "redirect"
    try:
        red = _code_of(client.get_object, "bucket", "obj")
    finally:
        STATE_A.mode = "ok"
    check("FTF-H027-P4-C", "a redirect is an S3Error and is never followed", red == "S3Error")
    x_before = len(STATE_X.requests)
    undeclared = S3Client(S3Endpoint("http", "127.0.0.2", PORT_X), CREDS, boundary=BOUNDARY)
    for call, why in (
        (lambda: undeclared.get_object("bucket", "obj"), "get_object"),
        (lambda: list(undeclared.stream_object("bucket", "obj")), "stream_object"),
        (lambda: list(undeclared.stream_object_windows("bucket", "obj")), "stream_object_windows"),
    ):
        check(
            "FTF-H027-P4-C",
            f"an undeclared endpoint is refused by the boundary: {why}",
            _code_of(call) == RouteBlockedByProfileError.code,
        )
    check(
        "FTF-H027-P4-C",
        "the undeclared listener received nothing",
        len(STATE_X.requests) == x_before,
    )
    other_surface = S3Client(
        S3Endpoint("http", "127.0.0.1", PORT_A), CREDS, boundary=BOUNDARY, surface="judge"
    )
    check(
        "FTF-H027-P4-C",
        "the client's surface is enforced (judge has no object store)",
        _code_of(other_surface.get_object, "bucket", "obj") == RouteBlockedByProfileError.code,
    )
    registry = S3Client(
        S3Endpoint("http", "127.0.0.1", PORT_A), CREDS, boundary=BOUNDARY, surface="registry"
    )
    check(
        "FTF-H027-P4-C",
        "a declared registry surface works",
        registry.get_object("b", "o")[0] == OBJECT,
    )
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()
    surfaces: dict[str, list] = {s: [] for s in BOUNDARY_SURFACES}
    surfaces["data"] = [
        {
            "name": "dead",
            "scheme": "http",
            "host": "127.0.0.1",
            "port": dead_port,
            "network": "127.0.0.1/32",
        }
    ]
    dead_b = parse_private_boundary({**_raw_doc(), "surfaces": surfaces})
    outage = S3Client(S3Endpoint("http", "127.0.0.1", dead_port), CREDS, boundary=dead_b)
    outage_exc: BaseException | None = None
    try:
        outage.get_object("bucket", "obj")
    except BaseException as e:  # noqa: BLE001
        outage_exc = e
    check(
        "FTF-H027-P4-C",
        "a dead declared endpoint is a URLError outage, as on the urllib path",
        type(outage_exc) is urllib.error.URLError,
    )
    STATE_A.mode = "truncate"
    try:
        cut_exc: BaseException | None = None
        try:
            list(client.stream_object("bucket", "obj"))
        except BaseException as e:  # noqa: BLE001
            cut_exc = e
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-C",
        "a stream cut mid-read is an OSError, as on the urllib path",
        isinstance(cut_exc, OSError),
    )
    plain = S3Client(S3Endpoint("http", "127.0.0.1", PORT_A), CREDS, boundary=None)
    check(
        "FTF-H027-P4-C",
        "without a boundary the client works as before",
        plain.get_object("bucket", "obj")[0] == OBJECT,
    )


def _err(fn: Any) -> BaseException | None:
    try:
        result = fn()
        if hasattr(result, "__next__"):
            list(result)
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


def test_client_edges() -> None:
    """Every branch of the routed read paths, on the boundary path."""
    client = S3Client(S3Endpoint("http", "127.0.0.1", PORT_A), CREDS, boundary=BOUNDARY)
    for kwargs, why in (({"chunk_size": 0}, "chunk 0"), ({"chunk_size": -1}, "chunk -1")):
        e = _err(lambda k=kwargs: client.stream_object("b", "obj", **k))
        check("FTF-H027-P4-C", f"stream_object refuses {why}", type(e) is ValueError)
    for kwargs, why in (
        ({"chunk_size": 0}, "chunk 0"),
        ({"window_bytes": 0}, "window 0"),
        ({"chunk_size": -5}, "chunk -5"),
        ({"window_bytes": -5}, "window -5"),
    ):
        e = _err(lambda k=kwargs: client.stream_object_windows("b", "obj", **k))
        check("FTF-H027-P4-C", f"stream_object_windows refuses {why}", type(e) is ValueError)
    check(
        "FTF-H027-P4-C",
        "chunk 1 is accepted",
        next(client.stream_object("b", "obj", chunk_size=1)) == OBJECT[:1],
    )
    e = _err(lambda: client.stream_object("b", "missing"))
    check(
        "FTF-H027-P4-C",
        "stream_object 404 is an S3Error carrying the real reason",
        type(e) is S3Error and e.status_code == 404 and e.message == "Not Found",
    )
    e = _err(lambda: client.stream_object_windows("b", "missing"))
    check(
        "FTF-H027-P4-C",
        "a windowed 404 is an S3Error carrying the real reason",
        type(e) is S3Error and e.status_code == 404 and e.message == "Not Found",
    )
    check(
        "FTF-H027-P4-C",
        "an empty object (416 bytes */0) yields nothing",
        list(client.stream_object_windows("b", "empty")) == [],
    )
    e = _err(lambda: client.stream_object_windows("b", "badrange"))
    check(
        "FTF-H027-P4-C",
        "a 416 for a non-empty object is an S3Error, not empty",
        type(e) is S3Error and e.status_code == 416,
    )
    for key, why in (
        ("plain200", "a 200 instead of 206"),
        ("noetag", "no ETag"),
        ("wrongstart", "a window that starts elsewhere"),
    ):
        e = _err(lambda k=key: client.stream_object_windows("b", k))
        check(
            "FTF-H027-P4-C",
            f"{why} is UnexpectedWindow",
            type(e) is S3Error and e.code == "UnexpectedWindow",
        )
    e = _err(lambda: client.stream_object_windows("b", "short206"))
    check(
        "FTF-H027-P4-C",
        "a window that ends short is ShortWindow",
        type(e) is S3Error and e.code == "ShortWindow",
    )
    STATE_A.mode = "grow"
    try:
        e = _err(lambda: client.stream_object_windows("b", "obj", window_bytes=1_000_000))
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-C",
        "a size change between windows is S3ObjectChanged",
        type(e) is S3ObjectChanged,
    )
    for first, later in (('"etag-1"', '"ETAG-1"'), ('"ETAG-1"', '"etag-1"')):
        STATE_A.mode = "ignore_ifmatch"
        STATE_A.etag = first
        try:
            gen = client.stream_object_windows("b", "obj", window_bytes=1_000_000)
            next(gen)
            STATE_A.etag = later
            e = _err(lambda g=gen: list(g))
        finally:
            STATE_A.etag = '"etag-1"'
            STATE_A.mode = "ok"
        check(
            "FTF-H027-P4-C",
            f"an ETag differing only in case is a changed object ({first})",
            type(e) is S3ObjectChanged,
        )
    url = f"http://127.0.0.1:{PORT_A}/b/o"
    STATE_A.mode = "badchunk"
    try:
        fetch_err = _err(lambda: pb.boundary_fetch(BOUNDARY, "data", url, **PROFILES))
        st = open_boundary_stream(BOUNDARY, "data", url, **PROFILES)
        try:
            stream_err = _err(lambda: st.read(10))
        finally:
            st.close()
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-S",
        "a malformed chunked body is a coded failure (fetch)",
        type(fetch_err) is BoundaryTransportError,
    )
    check(
        "FTF-H027-P4-S",
        "a malformed chunked body is a coded failure (stream)",
        type(stream_err) is BoundaryTransportError,
    )
    STATE_A.mode = "truncate"
    try:
        trunc = _err(lambda: pb.boundary_fetch(BOUNDARY, "data", url, **PROFILES))
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4-S",
        "boundary_fetch: a truncated body is a coded failure",
        type(trunc) is BoundaryTransportError,
    )
    st0 = open_boundary_stream(BOUNDARY, "data", url, **PROFILES)
    with st0:
        check(
            "FTF-H027-P4-S", "an unread stream holds its connection", not st0._response.isclosed()
        )
    check(
        "FTF-H027-P4-S",
        "leaving an unread stream's context closes its connection",
        st0._response.isclosed(),
    )
    st = open_boundary_stream(BOUNDARY, "data", url, **PROFILES)
    with st as entered:
        check("FTF-H027-P4-S", "a stream's context manager yields the stream", entered is st)
        entered.read()
    check(
        "FTF-H027-P4-S",
        "leaving the stream's context closes its connection",
        st._response.isclosed(),
    )
    st2 = open_boundary_stream(BOUNDARY, "data", url, **PROFILES)
    check("FTF-H027-P4-S", "before close() the unread stream is open", not st2._response.isclosed())
    st2.close()
    check("FTF-H027-P4-S", "close() closes the connection", st2._response.isclosed())
    import urllib.request as ur

    req = ur.Request(url, method="GET")
    r = client._open(req)
    with r as entered_r:
        check(
            "FTF-H027-P4-C", "the client response's context manager yields itself", entered_r is r
        )
        entered_r.read()
    check(
        "FTF-H027-P4-C",
        "leaving the client response closes the connection",
        r._stream._response.isclosed(),
    )
    r0 = client._open(req)
    with r0:
        check(
            "FTF-H027-P4-C",
            "an unread client response holds its connection",
            not r0._stream._response.isclosed(),
        )
    check(
        "FTF-H027-P4-C",
        "leaving an unread client response closes the connection",
        r0._stream._response.isclosed(),
    )
    r2 = client._open(req)
    check(
        "FTF-H027-P4-C",
        "before close() the client response is open",
        not r2._stream._response.isclosed(),
    )
    r2.close()
    check(
        "FTF-H027-P4-C",
        "the client response's close() closes the connection",
        r2._stream._response.isclosed(),
    )


def test_runtime() -> None:
    script = (
        "import sys; sys.path[:0]=[{root!r},{api!r}]\n"
        "import packages.security.privacy_boundary as pb\n"
        "b = pb.runtime_private_boundary(); print(b.boundary_id if b else 'NONE')\n"
        "print(pb.runtime_private_boundary() is b)\n"
    ).format(root=str(ROOT), api=str(ROOT / "apps" / "api"))
    env = {k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"}
    unset = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    check("FTF-H027-P4-R", "unset: no boundary", unset.stdout.split() == ["NONE", "True"])
    committed = str(ROOT / "infra" / "policies" / "private_data_plane.yaml")
    ok = subprocess.run(
        [sys.executable, "-c", script],
        env={**env, "SOVRA_PRIVATE_BOUNDARY": committed},
        capture_output=True,
        text=True,
    )
    check(
        "FTF-H027-P4-R",
        "set: the committed boundary loads once and is cached",
        ok.stdout.split() == ["sovra-local-stack", "True"],
    )
    bad = subprocess.run(
        [sys.executable, "-c", script],
        env={**env, "SOVRA_PRIVATE_BOUNDARY": str(ROOT / "no-such.yaml")},
        capture_output=True,
        text=True,
    )
    check(
        "FTF-H027-P4-R",
        "set to a missing file: fails closed with the manifest error",
        bad.returncode != 0 and "InvalidBoundaryManifestError" in bad.stderr,
    )
    empty = subprocess.run(
        [sys.executable, "-c", script],
        env={**env, "SOVRA_PRIVATE_BOUNDARY": ""},
        capture_output=True,
        text=True,
    )
    check(
        "FTF-H027-P4-R",
        "set but empty: a misconfiguration that fails closed, never silently unset",
        empty.returncode != 0 and "InvalidBoundaryManifestError" in empty.stderr,
    )
    no_yaml = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['yaml'] = None; sys.path[:0] = [{root!r}, {api!r}]\n"
            "from app.services.storage_semantics_client import S3Client, S3Endpoint, "
            "S3Credentials\n"
            "c = S3Client(S3Endpoint('http', '127.0.0.1', 1), S3Credentials('a', 'b'))\n"
            "print(c._boundary is None)".format(root=str(ROOT), api=str(ROOT / "apps" / "api")),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    check(
        "FTF-H027-P4-R",
        "without PyYAML the storage client imports and works while the boundary is unset",
        no_yaml.returncode == 0 and no_yaml.stdout.split() == ["True"],
    )
    pb._RUNTIME.clear()
    os.environ["SOVRA_PRIVATE_BOUNDARY"] = committed
    try:
        client = S3Client(S3Endpoint("http", "127.0.0.1", 8333), CREDS)
        check(
            "FTF-H027-P4-R",
            "S3Client picks the process boundary by default",
            client._boundary is not None and client._boundary.boundary_id == "sovra-local-stack",
        )
    finally:
        del os.environ["SOVRA_PRIVATE_BOUNDARY"]
        pb._RUNTIME.clear()
    check(
        "FTF-H027-P4-R",
        "a missing manifest error is the coded manifest error",
        InvalidBoundaryManifestError.code == "boundary_manifest_invalid",
    )


BOUNDARY_MODULE = ROOT / "packages" / "security" / "privacy_boundary.py"
CLIENT_MODULE = ROOT / "apps" / "api" / "app" / "services" / "storage_semantics_client.py"
FAULTS: list[tuple[Path, str, str, str]] = [
    (
        BOUNDARY_MODULE,
        "an empty SOVRA_PRIVATE_BOUNDARY silently disables the boundary",
        r"None if path is None else load_private_boundary",
        "None if not path else load_private_boundary",
    ),
    (
        BOUNDARY_MODULE,
        "a truncated stream passes as complete",
        r"        if \(\n            \(self\._response\.length or 0\) > 0\n",
        "        if False and (\n            (self._response.length or 0) > 0\n",
    ),
    (
        BOUNDARY_MODULE,
        "urllib path taken even with a boundary",
        # FTF-H012-P3-F2 (Control-plane ruling): the no-boundary branch is now the bounded plain
        # path; the fault is the same -- the plain path taken even with a boundary.
        r"    if boundary is None:\n"
        r"        return _plain_urlopen\(request, timeout=timeout, deadline=deadline, "
        r"body_budget=body_budget\)",
        "    if True:\n        return _plain_urlopen(request, timeout=timeout, deadline=deadline, "
        "body_budget=body_budget)",
    ),
    (
        CLIENT_MODULE,
        "client ignores its surface",
        r"surface=self\._surface",
        'surface="data"',
    ),
    (
        BOUNDARY_MODULE,
        "boundary refusal swallowed as an outage",
        r"    except BoundaryTransportError:\n        raise urllib\.error\.URLError",
        "    except Exception:\n        raise urllib.error.URLError",
    ),
    (
        BOUNDARY_MODULE,
        "non-2xx stream treated as success",
        r"    if stream\.status >= 300:\n        try:",
        "    if stream.status >= 400:\n        try:",
    ),
    (
        CLIENT_MODULE,
        "client ignores SOVRA_PRIVATE_BOUNDARY",
        r"            runtime_private_boundary\(\)\n            if boundary is _FROM_ENVIRONMENT",
        "            None\n            if boundary is _FROM_ENVIRONMENT",
    ),
    (
        BOUNDARY_MODULE,
        "stream admits on the data surface whatever the caller's surface",
        r"        surface,\n        url,\n        organization_profile=organization_profile,\n"
        r"        project_profile=project_profile,\n        job_profile=job_profile,\n"
        r"        authorization=authorization,\n        headers=headers,\n"
        r"        timeout=timeout,\n        allow_telemetry=False,",
        '        "data",\n        url,\n        organization_profile=organization_profile,\n'
        "        project_profile=project_profile,\n        job_profile=job_profile,\n"
        "        authorization=authorization,\n        headers=headers,\n"
        "        timeout=timeout,\n        allow_telemetry=True,",
    ),
    (
        BOUNDARY_MODULE,
        "stream read errors escape uncoded",
        r'            raise BoundaryTransportError\("in-boundary read failed"\) from None',
        "            raise",
    ),
    (
        BOUNDARY_MODULE,
        "boundary_profiles weaker than the floor",
        r'"project_profile": checked\.profile,',
        '"project_profile": "standard",',
    ),
    (
        BOUNDARY_MODULE,
        "runtime ignores the environment",
        r"_RUNTIME\[\"boundary\"\] = None if path is None else load_private_boundary\(path\)",
        '_RUNTIME["boundary"] = None',
    ),
    (BOUNDARY_MODULE, "stream allows any method", r"method not in _STREAM_METHODS:", "False:"),
]


def run_faults() -> None:
    originals = {p: p.read_text(encoding="utf-8") for p in (BOUNDARY_MODULE, CLIENT_MODULE)}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(
                pattern, replacement.replace("\\", "\\\\"), originals[path], count=1
            )
            check("FTF-H027-P4-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P4-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            path.write_text(text, encoding="utf-8")
    for path, text in originals.items():
        check(
            "FTF-H027-P4-FAULT",
            f"restored byte-identical: {path.name}",
            path.read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    test_stream()
    test_client()
    test_client_edges()
    test_runtime()
    if os.environ.get("FTFH027P4_SUITE_FAULT") != "1" and not FAILURES and not UNDER_MUTATION_GATE:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4a: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4a: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
