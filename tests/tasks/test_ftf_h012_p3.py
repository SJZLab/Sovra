#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="union-attr,arg-type,return-value,func-returns-value,misc,attr-defined,assignment,name-defined,method-assign,valid-type"
"""FTF-H012-P3 negative-test proof -- the REST JSON / agent-trace source connector on the shared
ingestion contract (FINE_TUNING_FACTORY_RELEASE_1.md Section 67.1 "REST JSON/JSONL" and "Agent
traces / production conversations" rows), without services.

`tests/integration/test_ftf_h012_p3_rest_ingestion.py` proves the same against a real HTTP server.
Here a fake paginated API answers the connector's requests through the FTF-H006 seam the P1 harness
already wires, and the runner is the real service on the P1 SQLite harness.

G  the grant is exact: config/credential keys, endpoint shape, names, params, page size, fields
   (required for traces), version/auth headers; the credential never prints
U  every request is one GET built from the grant: fixed params, page size, the cursor, all encoded
S  status verdicts; 429 retried after the source's Retry-After (capped), then blocked
B  a page body is bounded; a cut body is transient
P  a page is exactly the declared contract: JSON object, records array of objects, cursor type,
   the declared version header present
E  the extract: one page per chunk, positions are cursors, resume from any watermark, the version
   pinned on every page, cursor loops, empty pages, approved fields only, the stored pin
V  the runner end to end: completed with the exact bytes, a version change refused, an outage and a
   rate limit resumed, refusals that store nothing, each REST type is the REST connector
Run: python3 tests/tasks/test_ftf_h012_p3.py
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import ipaddress
import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import source_rest as rest  # noqa: E402
from app.datasets.source_ingestion import ExtractProgress, advance_extract  # noqa: E402
from app.datasets.source_s3 import SourceTransport  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "h012p1", Path(__file__).with_name("test_ftf_h012_p1.py")
)
assert _spec is not None and _spec.loader is not None
h1 = importlib.util.module_from_spec(_spec)
sys.modules["h012p1"] = h1
_spec.loader.exec_module(h1)

FAILURES: list[str] = []
MIB = 1024**2
CONFIG: dict[str, Any] = {
    "endpoint": "https://api.customer.example:8443/v2/conversations",
    "params": {"from": "2026-11-01", "to": "2026-11-30"},
    "records_field": "items",
    "cursor_field": "next",
    "cursor_param": "after",
    "page_size_param": "limit",
    "page_size": 50,
    "version_header": "X-Snapshot-Id",
    "auth_header": "Authorization",
    "fields": ["id", "messages", "label"],
}
CREDENTIAL = json.dumps({"value": "Bearer tok-SECRET-55"})
# FTF-H012-P4: a trace grant declares its time scope and a schema covering what it exports; every
# record below carries an in-range `at`. Not exported, so the extracts this proof checks are
# unchanged.
TRACE_RANGE = {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"}


def traced(config: Any, source_type: str = "agent_traces") -> Any:
    if source_type not in rest.TRACE_SOURCE_TYPES or not isinstance(config, dict):
        return config
    listed = config.get("fields")
    schema: dict[str, Any] = {
        f: sorted(rest.TRACE_TYPES) for f in (listed if isinstance(listed, list) else [])
    }
    schema["at"] = "string"
    return {
        **config,
        "time_field": "at",
        "time_range": TRACE_RANGE,
        "time_params": {"start": "since", "end": "until"},
        "trace_schema": schema,
    }


NETS = (ipaddress.ip_network("10.0.0.0/8"),)


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [FTF-H012-P3 {criterion}] {description}")


def code_of(fn: Any) -> str | None:
    return h1.code_of(fn)


def grant(source_type: str = "agent_traces", **changes: Any) -> rest.RestSourceGrant:
    return rest.parse_rest_source_grant(
        traced({**CONFIG, **changes}, source_type), CREDENTIAL, source_type=source_type
    )


def record(i: int) -> dict[str, Any]:
    return {
        "id": i,
        "messages": [
            {"role": "user", "content": f"سؤال {i}"},
            {"role": "assistant", "content": "جواب " + "y" * (i % 9)},
        ],
        "label": "good" if i % 2 else None,
        "at": f"2026-11-{1 + i % 28:02d}T00:00:00Z",
        "internal_score": 0.5,
        "customer_email": f"c{i}@example.com",
    }


def expected_lines(
    records: list[dict[str, Any]], fields: tuple[str, ...] | None = ("id", "messages", "label")
) -> bytes:
    # One join, not `+=` per record: the expected bytes run to megabytes, and repeated bytes
    # concatenation made this helper quadratic (most of the proof's run time).
    return b"".join(
        json.dumps(
            r if fields is None else {f: r.get(f) for f in fields},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
        for r in records
    )


class FakeAPI:
    """A cursor-paginated collection with a declared snapshot id. `handle(url, headers)` answers
    as the P1 harness's `wire()` expects."""

    def __init__(self, n: int = 120, page: int = 50) -> None:
        self.records = [record(i) for i in range(1, n + 1)]
        self.page = page
        self.version = "snap-1"
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.statuses: list[tuple[int, dict[str, str]]] = []  # served before any page, in order
        self.version_header = "X-Snapshot-Id"
        self.cursor_override: dict[str, Any] = {}
        self.body_override: bytes | None = None
        # The version served for the page starting at a given offset (overrides `version`).
        self.version_at: dict[str, str] = {}
        # A non-numeric cursor the API hands out, and the offset it stands for.
        self.aliases: dict[str, str] = {}

    def handle(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        self.requests.append((url, dict(headers)))
        if self.statuses:
            status, extra = self.statuses.pop(0)
            return status, extra, b"{}"
        query = parse_qs(urlsplit(url).query)
        after = query.get("after", ["0"])[0]
        start = int(self.aliases.get(after, after))
        limit = int(query.get("limit", [str(self.page)])[0])
        chunk = self.records[start : start + limit]
        following: Any = str(start + limit) if start + limit < len(self.records) else None
        if str(start) in self.cursor_override:
            following = self.cursor_override[str(start)]
        body = self.body_override or json.dumps({"items": chunk, "next": following}).encode()
        version = self.version_at.get(str(start), self.version)
        h = {self.version_header: version} if version is not None else {}
        return 200, h, body


def transport() -> SourceTransport:
    return SourceTransport(rest.rest_policy(grant(), NETS), None)


def read_all(
    g: rest.RestSourceGrant, api: FakeAPI, snap: rest.RestSnapshot, max_parts: int = 1
) -> tuple[bytes, list[Any]]:
    parts: list[bytes] = []
    commits: list[Any] = []
    progress = ExtractProgress(position=None)
    with h1.wire(api):
        while not progress.done:
            progress = advance_extract(
                lambda p: rest.rest_extract_chunks(g, snap, transport(), p, sleep=lambda s: None),
                progress,
                part_bytes=5 * MIB,
                max_parts=max_parts,
                upload_part=lambda n, d: parts.append(d) or f"e{n}",
                commit=lambda p: commits.append(p.to_json()),
            )
    return b"".join(parts), commits


# ------------------------------------------------------------------------------------------------


def part_g() -> None:
    g = grant()
    check(
        "G-OK",
        "a complete trace grant parses",
        (g.scheme, g.host, g.port, g.endpoint)
        == ("https", "api.customer.example", 8443, CONFIG["endpoint"])
        and g.params == (("from", "2026-11-01"), ("to", "2026-11-30"))
        and (g.records_field, g.cursor_field, g.cursor_param, g.page_size_param, g.page_size)
        == ("items", "next", "after", "limit", 50)
        and (g.version_header, g.auth_header) == ("x-snapshot-id", "authorization")
        and g.fields == ("id", "messages", "label")
        and g.credential == "Bearer tok-SECRET-55",
    )
    check(
        "G-REPR",
        "the grant never prints its credential",
        "SECRET" not in repr(g) and "Bearer" not in repr(g),
    )
    check("G-PORT", "a default https port", grant(endpoint="https://api.example/v1").port == 443)
    for endpoint in (
        "http://api.example/v1",
        "http://10.1.2.3:8080/v1/items",
        "HTTP://api.example/v1",
    ):
        check(
            "G-TLS",
            f"a plain http endpoint ({endpoint}) is never accepted (control-plane TLS ruling)",
            code_of(lambda endpoint=endpoint: grant(endpoint=endpoint)) == "source_config_invalid",
        )
    check(
        "G-TLS",
        "the scheme is spelled exactly: HTTPS:// is refused",
        code_of(lambda: grant(endpoint="HTTPS://api.example/v1")) == "source_config_invalid",
    )
    # Query parameter names are case-sensitive: names differing only in case are distinct.
    for label, changes in (
        (
            "a cursor param differing from a fixed param by case",
            {"cursor_param": "After", "params": {"after": "x"}},
        ),
        (
            "a page size param differing from a fixed param by case",
            {"page_size_param": "Limit", "params": {"limit": "x"}},
        ),
        (
            "page size and cursor params differing by case",
            {"cursor_param": "After", "page_size_param": "after"},
        ),
    ):
        check(
            "G-CASE",
            f"{label} is accepted",
            code_of(lambda changes=changes: grant(**changes)) is None,
        )
    bad: dict[str, Any] = {
        "not a mapping": ["x"],
        "a missing key": {k: v for k, v in CONFIG.items() if k != "fields"},
        "an extra key": {**CONFIG, "script": "x"},
        "an ftp endpoint": {**CONFIG, "endpoint": "ftp://api.example/x"},
        "an endpoint with a query": {**CONFIG, "endpoint": "https://api.example/x?admin=1"},
        "an endpoint with an empty query": {**CONFIG, "endpoint": "https://api.example/x?"},
        "an endpoint with a fragment": {**CONFIG, "endpoint": "https://api.example/x#y"},
        "an endpoint with an empty fragment": {**CONFIG, "endpoint": "https://api.example/x#"},
        "an endpoint with user info": {**CONFIG, "endpoint": "https://u:p@api.example/x"},
        "an endpoint with a user only": {**CONFIG, "endpoint": "https://u@api.example/x"},
        "an endpoint with a space": {**CONFIG, "endpoint": "https://api.example/a b"},
        "an endpoint with a control char": {**CONFIG, "endpoint": "https://api.example/a\nb"},
        "an endpoint with a bad port": {**CONFIG, "endpoint": "https://api.example:99999/x"},
        "an endpoint with no host": {**CONFIG, "endpoint": "https:///x"},
        "an endpoint not a string": {**CONFIG, "endpoint": 5},
        "an endpoint over 2048 chars": {**CONFIG, "endpoint": "https://api.example/" + "a" * 2048},
        "params a list": {**CONFIG, "params": [["from", "x"]]},
        "17 params": {**CONFIG, "params": {f"p{i}": "v" for i in range(17)}},
        "a param name with a space": {**CONFIG, "params": {"a b": "x"}},
        "a param value a number": {**CONFIG, "params": {"from": 5}},
        "a param value with a newline": {**CONFIG, "params": {"from": "a\nb"}},
        "a param value over 512 chars": {**CONFIG, "params": {"from": "a" * 513}},
        "a param shadowing the cursor": {**CONFIG, "params": {"after": "999"}},
        "a param shadowing the page size": {**CONFIG, "params": {"limit": "100000"}},
        "the page size param equal to the cursor param": {**CONFIG, "page_size_param": "after"},
        "page size 0": {**CONFIG, "page_size": 0},
        "page size 1001": {**CONFIG, "page_size": 1001},
        "page size a string": {**CONFIG, "page_size": "50"},
        "page size a bool": {**CONFIG, "page_size": True},
        "records field with a path": {**CONFIG, "records_field": "data/items"},
        "records field an expression": {**CONFIG, "records_field": "items[0]"},
        "cursor field blank": {**CONFIG, "cursor_field": ""},
        "cursor param a number": {**CONFIG, "cursor_param": 3},
        "version header Host": {**CONFIG, "version_header": "Host"},
        "version header with a colon": {**CONFIG, "version_header": "X-A: b"},
        "version header equal to the auth header": {**CONFIG, "version_header": "authorization"},
        "auth header Cookie": {**CONFIG, "auth_header": "Cookie"},
        "auth header Accept": {**CONFIG, "auth_header": "Accept"},
        "auth header Proxy-Authorization": {**CONFIG, "auth_header": "Proxy-Authorization"},
        "auth header proxy-anything": {**CONFIG, "auth_header": "proxy-x"},
        "auth header Content-Length": {**CONFIG, "auth_header": "Content-Length"},
        "auth header a number": {**CONFIG, "auth_header": 1},
        "fields null for a trace export": {**CONFIG, "fields": None},
        "fields empty": {**CONFIG, "fields": []},
        "fields a string": {**CONFIG, "fields": "id"},
        "a duplicate field": {**CONFIG, "fields": ["id", "id"]},
        "a field path": {**CONFIG, "fields": ["messages.content"]},
        "257 fields": {**CONFIG, "fields": [f"f{i}" for i in range(257)]},
    }
    for label, config in bad.items():
        check(
            "G-CONFIG",
            f"{label}: source_config_invalid",
            code_of(
                lambda config=config: rest.parse_rest_source_grant(
                    traced(config), CREDENTIAL, source_type="agent_traces"
                )
            )
            == "source_config_invalid",
        )
    for label, credential in {
        "not JSON": "Bearer x",
        "not a string": {"value": "x"},
        "a missing value": json.dumps({}),
        "an extra key": json.dumps({"value": "x", "header": "y"}),
        "a blank value": json.dumps({"value": ""}),
        "a value with a newline": json.dumps({"value": "a\r\nX-Injected: 1"}),
        "a value that is not latin-1": json.dumps({"value": "Bearer \u4e2d"}),
        "a value with U+2028": json.dumps({"value": "Bearer a\u2028b"}),
        "a value a number": json.dumps({"value": 5}),
        "a value over 4096 chars": json.dumps({"value": "a" * 4097}),
    }.items():
        check(
            "G-CREDENTIAL",
            f"a credential {label}: source_config_invalid",
            code_of(
                lambda credential=credential: rest.parse_rest_source_grant(
                    CONFIG, credential, source_type="api"
                )
            )
            == "source_config_invalid",
        )
    for label, (source_type, changes) in {
        "an api grant with no field list": ("api", {"fields": None}),
        "an api grant with fields": ("api", {}),
        "a production conversation export": ("production_conversations", {}),
        "no page size param": ("agent_traces", {"page_size_param": None}),
        "no params": ("agent_traces", {"params": {}}),
        "16 params": ("agent_traces", {"params": {f"p{i}": "v" for i in range(16)}}),
        "page size 1": ("agent_traces", {"page_size": 1}),
        "page size 1000": ("agent_traces", {"page_size": 1000}),
        "256 fields": ("agent_traces", {"fields": [f"f{i}" for i in range(256)]}),
        "a single field": ("agent_traces", {"fields": ["id"]}),
        "a 512-char param value": ("agent_traces", {"params": {"from": "a" * 512}}),
        "a 4096-char credential": ("agent_traces", {}),
        "an https endpoint on a private address with a path": (
            "agent_traces",
            {"endpoint": "https://10.1.2.3:8443/v1/items"},
        ),
    }.items():
        credential = json.dumps({"value": "a" * 4096}) if "4096" in label else CREDENTIAL
        check(
            "G-OK",
            f"{label} parses",
            code_of(
                lambda source_type=source_type, changes=changes, credential=credential: (
                    rest.parse_rest_source_grant(
                        traced({**CONFIG, **changes}, source_type),
                        credential,
                        source_type=source_type,
                    )
                )
            )
            is None,
        )
    for source_type in ("s3", "Agent_Traces", "API", " api"):
        check(
            "G-TYPES",
            f"a grant for connection type {source_type!r} is refused",
            code_of(
                lambda source_type=source_type: rest.parse_rest_source_grant(
                    traced(CONFIG, source_type), CREDENTIAL, source_type=source_type
                )
            )
            == "source_config_invalid",
        )
    check(
        "G-HEADERS",
        "the version and credential headers differ case-insensitively",
        code_of(lambda: grant(version_header="AUTHORIZATION")) == "source_config_invalid",
    )
    check(
        "G-POLICY",
        "the outbound policy allows https only, on the grant's port",
        rest.rest_policy(grant(), NETS).allowed_schemes == frozenset({"https"})
        and rest.rest_policy(grant(), NETS).allowed_ports == frozenset({8443}),
    )
    check(
        "G-TYPES",
        "the REST connector serves exactly api and the two trace types",
        rest.REST_SOURCE_TYPES == frozenset({"api", "agent_traces", "production_conversations"})
        and rest.TRACE_SOURCE_TYPES == frozenset({"agent_traces", "production_conversations"}),
    )


def part_u() -> None:
    # FTF-H012-P4: an `api` grant, whose URL carries no trace time scope (pinned in part P4).
    g = grant("api", params={"from": "2026-11-01", "q": "a&b=c d/é"})
    first = rest._url(g, None)
    check(
        "U-FIRST",
        f"the first page: fixed params (sorted, encoded) and the page size ({first})",
        first == CONFIG["endpoint"] + "?from=2026-11-01&q=a%26b%3Dc%20d%2F%C3%A9&limit=50",
    )
    check(
        "U-CURSOR",
        "a source cursor is encoded, never spliced",
        rest._url(g, "x&admin=1#") == first + "&after=x%26admin%3D1%23",
    )
    bare = grant("api", params={}, page_size_param=None)
    check(
        "U-BARE",
        "no params and no page size: the endpoint alone",
        rest._url(bare, None) == CONFIG["endpoint"],
    )
    check("U-BARE", "and a cursor alone", rest._url(bare, "7") == CONFIG["endpoint"] + "?after=7")
    api = FakeAPI()
    with h1.wire(api):
        rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
    url, headers = api.requests[-1]
    check(
        "U-HEADERS",
        f"the credential travels only in the declared auth header ({sorted(headers)})",
        headers == {"authorization": "Bearer tok-SECRET-55", "accept": "application/json"}
        and "SECRET" not in url,
    )
    check(
        "U-POLICY",
        "the FTF-H006 policy is exactly the grant's scheme and port, no redirects, the allowlist",
        (
            lambda p: (
                p.allowed_schemes,
                p.allowed_ports,
                p.allow_redirects,
                p.explicit_private_allowlist,
            )
        )(rest.rest_policy(grant(), NETS))
        == (frozenset({"https"}), frozenset({8443}), False, NETS),
    )


def part_s() -> None:
    for status, want in {
        401: "source_access_denied",
        403: "source_access_denied",
        404: "source_changed",
        410: "source_changed",
        500: "source_unavailable~",
        503: "source_unavailable~",
        599: "source_unavailable~",
        400: "source_unexpected_response",
        302: "source_unexpected_response",
        204: "source_unexpected_response",
        600: "source_unexpected_response",
        499: "source_unexpected_response",
    }.items():
        api = FakeAPI()
        api.statuses = [(status, {})]
        with h1.wire(api):
            got = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
        check("S-STATUS", f"HTTP {status} is {want} (got {got})", got == want)
    sleeps: list[float] = []
    api = FakeAPI()
    # FTF-H012-P4 (control-plane ruling (4)): a Retry-After the step can wait on its own clock
    # (at most 5 s) is waited; a longer one ends the step `source_rate_limited` with its seconds
    # (the next step's `not_before`), never a capped wait. Pinned further in FTF-H012-P4.
    api.statuses = [(429, {"Retry-After": "3"}), (429, {"Retry-After": "120"})]
    with h1.wire(api) as streams:
        got = code_of(lambda: rest.snapshot_rest_source(grant(), transport(), sleep=sleeps.append))
    check(
        "S-429",
        f"429 is retried after a Retry-After the step can wait; a longer one is a transient "
        f"source_rate_limited ({got}, {sleeps})",
        got == "source_rate_limited~" and sleeps == [3.0] and len(api.requests) == 2,
    )
    check(
        "S-429",
        "every answered stream is closed, retried ones included",
        all(s.closed for s in streams),
    )
    now = h1.NOW
    for value, want in {
        None: 1.0,
        "0": 0.0,
        "5": 5.0,
        "900": 900.0,
        "abc": "source_retry_after_invalid",
        "nan": "source_retry_after_invalid",
        "-4": "source_retry_after_invalid",
        "4.5": "source_retry_after_invalid",
        "901": "source_retry_after_excessive",
    }.items():
        got_wait: object = code_of(lambda value=value: rest._retry_after(value, now))
        if got_wait is None:
            got_wait = rest._retry_after(value, now)
        check(
            "S-RETRY-AFTER", f"Retry-After {value!r} is {want} (got {got_wait})", got_wait == want
        )
    api = FakeAPI()
    api.statuses = [(429, {})] * 3
    sleeps = []
    with h1.wire(api):
        got = code_of(lambda: rest.snapshot_rest_source(grant(), transport(), sleep=sleeps.append))
    check(
        "S-429",
        f"a third 429 is a transient source_rate_limited, after exactly two waits ({got}, {sleeps})",
        got == "source_rate_limited~" and sleeps == [1.0, 1.0] and len(api.requests) == 3,
    )
    check(
        "S-429",
        "two retries, three requests at most; a step waits at most 5 s at a time",
        rest.RATE_LIMIT_RETRIES == 2 and h1.si.MAX_STEP_WAIT_S == 5.0,
    )
    import ssl as _ssl

    unverified = h1.OutboundGuardError("certificate")
    unverified.__cause__ = _ssl.SSLCertVerificationError("certificate verify failed")
    other_ssl = h1.OutboundGuardError("tls")
    other_ssl.__cause__ = _ssl.SSLError("handshake")
    for exc, want in {
        unverified: "source_tls_unverified",
        other_ssl: "source_unavailable~",
        h1.OutboundGuardError("x"): "source_unavailable~",
        h1.OutboundPolicyError("x"): "source_refused_by_policy",
        OSError("x"): "source_unavailable~",
    }.items():
        with h1.wire(FakeAPI(), stream_error=exc):
            got = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
        check("S-REFUSAL", f"{type(exc).__name__} before an answer is {want}", got == want)


def part_b() -> None:
    api = FakeAPI()
    saved = rest.MAX_PAGE_BYTES
    try:
        body = json.dumps({"items": api.records[:50], "next": None}).encode()
        rest.MAX_PAGE_BYTES = len(body)
        with h1.wire(api):
            at = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
        rest.MAX_PAGE_BYTES = len(body) - 1
        with h1.wire(api) as streams:
            over = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
    finally:
        rest.MAX_PAGE_BYTES = saved
    check(
        "B-SIZE",
        f"a page of exactly the limit is read; one byte over is source_page_too_large ({at}, {over})",
        at is None and over == "source_page_too_large",
    )
    check("B-SIZE", "the refused stream is closed", streams[-1].closed)
    check(
        "B-SIZE",
        "pages are bounded at 16 MiB and 100000 pages",
        (rest.MAX_PAGE_BYTES, rest.MAX_PAGES, rest.MAX_PAGE_SIZE) == (16 * MIB, 100_000, 1000),
    )

    class Cut(h1.FakeStream):
        def read_chunk(self, size: int) -> bytes:
            raise OSError("reset")

    saved_stream = h1.s3.guarded_stream_fetch
    h1.s3.guarded_stream_fetch = lambda url, policy, **kw: Cut(
        200, {"X-Snapshot-Id": "snap-1"}, b""
    )
    try:
        got = code_of(lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None))
    finally:
        h1.s3.guarded_stream_fetch = saved_stream
    check(
        "B-CUT", "a body cut mid-read is a transient source_truncated", got == "source_truncated~"
    )
    import http.client as _hc

    for read_error in (_hc.IncompleteRead(b"x"), _hc.HTTPException("bad chunk")):

        class BadRead(h1.FakeStream):
            def read_chunk(self, size: int, error: BaseException = read_error) -> bytes:
                raise error

        h1.s3.guarded_stream_fetch = lambda url, policy, **kw: BadRead(
            200, {"X-Snapshot-Id": "snap-1"}, b""
        )
        try:
            got = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
        finally:
            h1.s3.guarded_stream_fetch = saved_stream
        check(
            "B-CUT",
            f"{type(read_error).__name__} while reading the body is a transient source_truncated (got {got})",
            got == "source_truncated~",
        )
    body = json.dumps({"items": [record(1)], "next": None}).encode()
    for label, length, want in (
        ("a body shorter than its Content-Length", str(len(body) + 10), "source_truncated~"),
        ("a body longer than its Content-Length", str(len(body) - 1), "source_truncated~"),
        ("a malformed Content-Length", "12a", "source_truncated~"),
        ("a superscript-digit Content-Length", "\u00b2", "source_truncated~"),
        ("a 5000-digit Content-Length", "9" * 5000, "source_truncated~"),
        ("a 21-digit Content-Length", "1" * 21, "source_truncated~"),
        ("a signed Content-Length", "+" + str(len(body)), "source_truncated~"),
        ("a body of exactly its Content-Length", str(len(body)), None),
    ):
        h1.s3.guarded_stream_fetch = lambda url, policy, length=length, **kw: h1.FakeStream(
            200, {"X-Snapshot-Id": "snap-1", "Content-Length": length}, body
        )
        try:
            got = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
        finally:
            h1.s3.guarded_stream_fetch = saved_stream
        check("B-LENGTH", f"{label}: {want} (got {got})", got == want)
    import http.client as _http

    for exc in (
        _http.BadStatusLine("garbage"),
        _http.LineTooLong("header line"),
        _http.HTTPException("got more than 100 headers"),
        _http.RemoteDisconnected("closed"),
    ):
        with h1.wire(FakeAPI(), stream_error=exc):
            got = code_of(
                lambda: rest.snapshot_rest_source(grant(), transport(), sleep=lambda s: None)
            )
        check(
            "B-MALFORMED",
            f"a malformed answer ({type(exc).__name__}) is a transient source_unavailable, never a raw error (got {got})",
            got == "source_unavailable~",
        )
    check(
        "B-LATIN1",
        "a latin-1 credential is accepted",
        code_of(
            lambda: rest.parse_rest_source_grant(
                CONFIG, json.dumps({"value": "Bearer caf\u00e9"}), source_type="api"
            )
        )
        is None,
    )


def part_p() -> None:
    def page(body: Any, version: str | None = "snap-1", **changes: Any) -> str | None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return code_of(lambda: rest._page(grant(**changes), version, raw))

    for label, body in {
        "not JSON": b"<html>",
        "not UTF-8": b"\xff\xfe{}",
        "an array": [],
        "a string": "items",
        "no records field": {"data": []},
        "records an object": {"items": {"a": 1}},
        "records null": {"items": None},
        "a record a string": {"items": ["x"]},
        "a record a list": {"items": [[1]]},
        "a cursor an object": {"items": [], "next": {"a": 1}},
        "a cursor a float": {"items": [], "next": 1.5},
        "a cursor a bool": {"items": [], "next": True},
        "a cursor over 2048 chars": {"items": [], "next": "c" * 2049},
    }.items():
        check(
            "P-CONTRACT",
            f"{label}: source_contract_unknown",
            page(body) == "source_contract_unknown",
        )
    for label, version in {
        "no version header": None,
        "a blank version": "",
        "a whitespace version": "  ",
    }.items():
        check(
            "P-VERSION",
            f"{label}: snapshot_unstable",
            page({"items": []}, version) == "snapshot_unstable",
        )
    ok = rest._page(grant(), "snap-1", json.dumps({"items": [{"a": 1}], "next": 42}).encode())
    check(
        "P-CURSOR",
        "an integer cursor is followed as text",
        ok.cursor == "42" and ok.records == [{"a": 1}],
    )
    for value in (None, ""):
        end = rest._page(grant(), "v", json.dumps({"items": [], "next": value}).encode())
        check("P-END", f"a {value!r} cursor ends the export", end.cursor is None)
    missing = rest._page(grant(), "v", json.dumps({"items": []}).encode())
    check("P-END", "a missing cursor field ends the export", missing.cursor is None)
    check(
        "P-CURSOR",
        "a 2048-char cursor is accepted",
        rest._page(grant(), "v", json.dumps({"items": [], "next": "c" * 2048}).encode()).cursor
        == "c" * 2048,
    )
    check(
        "P-LINE",
        "a NaN in a record is source_contract_unknown (no non-JSON output)",
        code_of(lambda: rest._line(grant("api", fields=None), {"x": float("nan")}))
        == "source_contract_unknown",
    )


def part_e() -> None:
    api = FakeAPI(n=120, page=50)
    g = grant()
    with h1.wire(api):
        snap = rest.snapshot_rest_source(g, transport(), sleep=lambda s: None, clock=lambda: h1.NOW)
    check(
        "E-PIN",
        "the pin is the first page's declared version",
        (snap.version, snap.first_page_records, snap.captured_at)
        == ("snap-1", 50, h1.NOW.isoformat()),
    )
    with h1.wire(api):
        chunks = list(rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None))
    check(
        "E-PAGES",
        "one chunk per page, positioned at the cursor that fetches it",
        # FTF-H012-P4: a position is the cursor plus the export's de-duplication state.
        [c.position.cursor for c in chunks] == [None, "50", "100"]
        and b"".join(c.data for c in chunks) == expected_lines(api.records),
    )
    check(
        "E-FIELDS",
        "only the approved fields leave the source (a missing one is null)",
        b"customer_email" not in b"".join(c.data for c in chunks)
        and b"internal_score" not in b"".join(c.data for c in chunks)
        and b'"label":null' in chunks[0].data,
    )
    whole_api = grant("api", fields=None)
    with h1.wire(api):
        whole = b"".join(
            c.data
            for c in rest.rest_extract_chunks(
                # FTF-H012-P4: an api export's pin has no trace scope.
                whole_api,
                dataclasses.replace(snap, trace=None),
                transport(),
                None,
                sleep=lambda s: None,
            )
        )
    check(
        "E-FIELDS",
        "an api grant with no field list exports whole records",
        whole == expected_lines(api.records, None),
    )
    with h1.wire(api):
        resumed = list(rest.rest_extract_chunks(g, snap, transport(), "100", sleep=lambda s: None))
    check(
        "E-RESUME",
        "reading from a cursor re-yields exactly the rest",
        b"".join(c.data for c in resumed) == expected_lines(api.records[100:]),
    )
    big = FakeAPI(n=30000, page=1000)
    for r in big.records:
        r["messages"][1]["content"] += " " + "z" * 400
    with h1.wire(big):
        bsnap = rest.snapshot_rest_source(g, transport(), sleep=lambda s: None)
    data, commits = read_all(g, big, bsnap)
    check(
        "E-MULTI",
        f"a multi-part extract is exact ({len(commits)} commits)",
        data == expected_lines(big.records) and len(commits) >= 3,
    )
    for watermark in commits[:-1]:
        progress = ExtractProgress.from_json(watermark)
        start = sum(size for _n, size, _e in watermark["parts"])
        tail: list[bytes] = []
        with h1.wire(big):
            while not progress.done:
                progress = advance_extract(
                    lambda p: rest.rest_extract_chunks(
                        g, bsnap, transport(), p, sleep=lambda s: None
                    ),
                    progress,
                    part_bytes=5 * MIB,
                    max_parts=1,
                    upload_part=lambda n, d, tail=tail: tail.append(d) or f"e{n}",
                    commit=lambda p: None,
                )
        check(
            "E-RESUME",
            f"resuming after {len(watermark['parts'])} part(s) yields exactly the rest",
            b"".join(tail) == data[start:],
        )
    api.version = "snap-2"
    with h1.wire(api):
        got = code_of(
            lambda: list(rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None))
        )
    check(
        "E-DRIFT", "a page served under another version is source_changed", got == "source_changed"
    )
    api.version = "snap-1"
    for label, served in {
        "another version": "snap-2",
        "an upper-cased version": "SNAP-1",
        "a version with a trailing space": "snap-1 ",
        "a version with a leading space": " snap-1",
        "a version with a suffix": "snap-1x",
        "a prefix of the version": "snap-",
    }.items():
        api.version_at = {"50": served}
        with h1.wire(api):
            got = code_of(
                lambda: list(
                    rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None)
                )
            )
        check(
            "E-DRIFT",
            f"page 2 of one step served under {label} ({served!r}) is source_changed (got {got})",
            got == "source_changed",
        )
        api.version_at = {"100": served}
        with h1.wire(api):
            got = code_of(
                lambda: list(
                    rest.rest_extract_chunks(g, snap, transport(), "100", sleep=lambda s: None)
                )
            )
        check(
            "E-DRIFT",
            f"the first page a resumed step reads, served under {label}, is source_changed (got {got})",
            got == "source_changed",
        )
    api.version_at = {}
    for label, override in {
        "a cursor pointing back to the same page": {"50": "50"},
        "a cursor cycle": {"50": "100", "100": "50"},
    }.items():
        api.cursor_override = override
        with h1.wire(api):
            got = code_of(
                lambda: list(
                    rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None)
                )
            )
        check("E-LOOP", f"{label}: source_cursor_loop", got == "source_cursor_loop")
    api.cursor_override = {"0": "0"}
    with h1.wire(api):
        got = code_of(
            lambda: list(rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None))
        )
    check(
        "E-LOOP",
        'a first page whose cursor is the first page again ("0" after none) is followed once, then a loop',
        got == "source_cursor_loop",
    )
    cased = FakeAPI(n=250)
    cased.cursor_override = {"0": "abc", "50": "ABC", "100": "x", "150": "Abc"}
    cased.aliases = {"abc": "50", "ABC": "100", "x": "150", "Abc": "200"}
    cased_chunks: list[Any] = []
    with h1.wire(cased):
        got = code_of(
            lambda: cased_chunks.extend(
                rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None)
            )
        )
    lines = b"".join(c.data for c in cased_chunks).splitlines()
    check(
        "E-LOOP",
        "cursors that differ only in letter case are distinct pages, never a loop "
        f"(abc -> ABC -> x -> Abc: {got}, {len(lines)} records)",
        got is None and len(lines) == 250,
    )
    api.cursor_override = {}
    saved = rest.MAX_PAGES
    try:
        rest.MAX_PAGES = 3
        with h1.wire(api):
            at = code_of(
                lambda: list(
                    rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None)
                )
            )
        rest.MAX_PAGES = 2
        with h1.wire(api):
            over = code_of(
                lambda: list(
                    rest.rest_extract_chunks(g, snap, transport(), None, sleep=lambda s: None)
                )
            )
    finally:
        rest.MAX_PAGES = saved
    check(
        "E-BOUND",
        f"an export of exactly MAX_PAGES pages completes; one more is source_too_many_pages ({at}, {over})",
        at is None and over == "source_too_many_pages",
    )
    gap = FakeAPI(n=10, page=5)
    gap.cursor_override = {"5": "x"}

    def handle(url: str, headers: dict[str, str], inner: Any = gap.handle) -> Any:
        if "after=x" in url:
            gap.requests.append((url, headers))
            return (
                200,
                {"X-Snapshot-Id": "snap-1"},
                json.dumps({"items": [], "next": "5b"}).encode(),
            )
        if "after=5b" in url:
            return (
                200,
                {"X-Snapshot-Id": "snap-1"},
                json.dumps({"items": [record(99)], "next": None}).encode(),
            )
        return inner(url, headers)

    gap.handle = handle
    g5 = grant(page_size=5)
    with h1.wire(gap):
        gsnap = rest.snapshot_rest_source(g5, transport(), sleep=lambda s: None)
        gchunks = list(rest.rest_extract_chunks(g5, gsnap, transport(), None, sleep=lambda s: None))
    check(
        "E-EMPTY",
        "an empty page in the middle yields no chunk and the export continues",
        [c.position.cursor for c in gchunks] == [None, "5", "5b"],
    )
    for label, position in {"an int": 5, "a list": ["5"], "a bool": True}.items():
        check(
            "E-WATERMARK",
            f"a watermark position that is {label}: watermark_invalid",
            code_of(
                lambda position=position: next(
                    rest.rest_extract_chunks(g, snap, transport(), position)
                )
            )
            == "watermark_invalid",
        )
    doc = snap.to_json()
    check(
        "E-DOC",
        "the stored pin reloads with its digest",
        rest.rest_snapshot_from_json(doc, snap.manifest_sha256, "t")
        # FTF-H012-P4: the pin also carries the declared record key (none) and trace scope.
        == rest.RestSnapshot("snap-1", 50, "t", record_key=None, trace=snap.trace),
    )
    for label, value in {
        "another content type": {**doc, "content_type": "text/csv"},
        "a blank version": {**doc, "version": ""},
        "a version a number": {**doc, "version": 5},
        "zero records": {**doc, "first_page_records": 0},
        "records a bool": {**doc, "first_page_records": True},
        "an extra key": {**doc, "x": 1},
        "a missing key": {k: v for k, v in doc.items() if k != "version"},
        "not a dict": [doc],
    }.items():
        check(
            "E-DOC",
            f"{label} (digest recomputed): snapshot_invalid",
            code_of(
                lambda value=value: rest.rest_snapshot_from_json(value, rest._digest(value), "t")
            )
            == "snapshot_invalid",
        )
    for label, digest in {
        "another digest": "0" * 64,
        "upper case": snap.manifest_sha256.upper(),
        "None": None,
    }.items():
        check(
            "E-DOC",
            f"{label}: snapshot_invalid",
            code_of(lambda digest=digest: rest.rest_snapshot_from_json(doc, digest, "t"))
            == "snapshot_invalid",
        )
    one = {**doc, "first_page_records": 1}
    check(
        "E-DOC",
        "a pin of one first-page record reloads",
        code_of(lambda: rest.rest_snapshot_from_json(one, rest._digest(one), "t")) is None,
    )
    empty = FakeAPI(n=0)
    with h1.wire(empty):
        check(
            "E-EMPTY",
            "an empty first page is source_empty",
            code_of(lambda: rest.snapshot_rest_source(g, transport(), sleep=lambda s: None))
            == "source_empty",
        )


def part_v() -> None:
    with h1.sqlite_world() as w:
        api = FakeAPI(n=24000, page=1000)
        for r in api.records:
            r["messages"][0]["content"] += " " + "ق" * 260
        w.source = api
        sleeps: list[float] = []
        runtime = w.runtime(private_networks=NETS, sleep=sleeps.append)

        def connect_rest(
            source_type: str = "agent_traces",
            config: dict[str, Any] | None = None,
            credential: str = CREDENTIAL,
        ) -> Any:
            cid = w.connect(
                source_type, config=traced(config or {**CONFIG, "page_size": 1000}, source_type)
            )
            w.secrets[w.connections[cid].credential_secret_ref] = credential
            return cid

        expected = expected_lines(api.records)
        cid = connect_rest()
        view, created = w.start(cid, "k-rest", runtime=runtime)
        check(
            "V-START",
            "a trace connection pins the collection version",
            created
            and view["source_type"] == "agent_traces"
            and view["status"] == "capturing"
            and view["snapshot_object_count"] == 1000
            and view["snapshot_source_bytes"] == 0,
        )
        row = w.rows()[-1]
        check(
            "V-START",
            "the stored pin and the first watermark",
            row.snapshot_json
            == {
                "version": "snap-1",
                "first_page_records": 1000,
                "content_type": "application/jsonl",
                # FTF-H012-P4: no record key declared, and the trace's pinned time scope.
                "record_key": None,
                "trace": {"time_field": "at", **TRACE_RANGE},
            }
            and row.watermark_json["position"] is None,
        )
        views = w.run_to_end(cid, view["id"], runtime=runtime)
        final = views[-1]
        check(
            "V-RUN",
            f"1-part steps complete ({[v['status'] for v in views]})",
            final["status"] == "completed" and len(views) >= 3,
        )
        stored = w.storage.objects[next(k for k in w.storage.objects)]
        check(
            "V-BYTES",
            "the dataset is exactly the approved fields of every record, in order",
            stored == expected,
        )
        check(
            "V-BYTES",
            "the recorded SHA-256 is of those bytes",
            final["content_sha256"] == hashlib.sha256(expected).hexdigest(),
        )
        check(
            "V-SECRET",
            "no credential, endpoint or field outside the grant is stored or shown",
            "SECRET" not in json.dumps(view)
            and "customer.example" not in json.dumps(final)
            and b"customer_email" not in stored,
        )

        # A version change between steps.
        cid = connect_rest()
        view, _ = w.start(cid, "k-drift", runtime=runtime)
        w.run(cid, view["id"], runtime=runtime)
        api.version = "snap-2"
        last = w.run_to_end(cid, view["id"], runtime=runtime)[-1]
        check(
            "V-DRIFT",
            f"a new collection version fails the export as source_changed ({last['status']}, {last['failure_code']})",
            (last["status"], last["failure_code"]) == ("failed", "source_changed")
            and last["dataset_id"] is None,
        )
        api.version = "snap-1"

        # An outage, then a rate limit, each blocks and the next step resumes exactly.
        cid = connect_rest()
        view, _ = w.start(cid, "k-outage", runtime=runtime)
        w.run(cid, view["id"], runtime=runtime)
        api.statuses = [(503, {})]
        blocked = w.run(cid, view["id"], runtime=runtime)
        check(
            "V-OUTAGE",
            "a 503 blocks the step as source_unavailable",
            (blocked["status"], blocked["last_error"]) == ("blocked", "source_unavailable"),
        )
        api.statuses = [(429, {"Retry-After": "2"})] * 3
        limited = w.run(cid, view["id"], runtime=runtime)
        check(
            "V-429",
            "a rate limit past the retries blocks the step as source_rate_limited",
            (limited["status"], limited["last_error"]) == ("blocked", "source_rate_limited")
            and sleeps[-2:] == [2.0, 2.0],
        )
        # FTF-H012-P4: no step calls the source before its Retry-After (`not_before`).
        w.clock[0] += timedelta(seconds=3)
        last = w.run_to_end(cid, view["id"], runtime=runtime)[-1]
        check(
            "V-RESUME",
            "the next steps complete with exactly the expected bytes",
            last["status"] == "completed"
            and last["content_sha256"] == hashlib.sha256(expected).hexdigest(),
        )

        before = len(w.rows())
        for label, (source_type, config, credential, want) in {
            "a trace export with no field list": (
                "agent_traces",
                {**CONFIG, "fields": None},
                CREDENTIAL,
                "source_config_invalid",
            ),
            "an endpoint with a query": (
                "api",
                {**CONFIG, "endpoint": CONFIG["endpoint"] + "?x=1"},
                CREDENTIAL,
                "source_config_invalid",
            ),
            "a bad credential": ("api", CONFIG, "token", "source_config_invalid"),
        }.items():
            cid = connect_rest(source_type, config, credential)
            check(
                "V-REFUSE",
                f"{label}: {want}",
                code_of(lambda cid=cid: w.start(cid, "k-ref", runtime=runtime)) == want,
            )
        cid = connect_rest()
        api.statuses = [(401, {})]
        check(
            "V-REFUSE",
            "a refused credential is source_access_denied",
            code_of(lambda: w.start(cid, "k-401", runtime=runtime)) == "source_access_denied",
        )
        api.version = None
        check(
            "V-REFUSE",
            "a source that declares no version is snapshot_unstable",
            code_of(lambda: w.start(cid, "k-nover", runtime=runtime)) == "snapshot_unstable",
        )
        api.version = "snap-1"
        check(
            "V-ENC",
            "the REST extract is UTF-8 only",
            code_of(lambda: w.start(cid, "k-enc", encoding="utf-16-le", runtime=runtime))
            == "encoding_not_allowed",
        )
        check(
            "V-ENC",
            "matched exactly ('UTF-8')",
            code_of(lambda: w.start(cid, "k-enc2", encoding="UTF-8", runtime=runtime))
            == "encoding_not_allowed",
        )
        check("V-REFUSE", "nothing was stored for any refusal", len(w.rows()) == before)

        for source_type in ("api", "production_conversations"):
            cid = connect_rest(source_type)
            view, created = w.start(cid, f"k-{source_type}", runtime=runtime)
            check(
                "V-TYPE",
                f"a {source_type} connection is the REST connector",
                created and view["source_type"] == source_type,
            )
        for variant in ("API", "api ", "Agent_traces", "traces"):
            cid = connect_rest(variant)
            check(
                "V-TYPE",
                f"source type {variant!r} is matched exactly (connector_not_available)",
                code_of(lambda cid=cid: w.start(cid, "k-var", runtime=runtime))
                == "connector_not_available",
            )
        boundary_runtime = w.runtime(
            boundary=h1.pb.parse_private_boundary(
                h1.yaml.safe_load(
                    (ROOT / "infra" / "policies" / "private_data_plane.yaml").read_text()
                )
            )
        )
        rg = grant()
        check(
            "V-BOUNDARY",
            "with a declared boundary the REST transport is the boundary's",
            boundary_runtime.rest_transport(rg).boundary is boundary_runtime.boundary
            and runtime.rest_transport(rg).boundary is None,
        )
        check(
            "V-BOUNDARY",
            "without one, the grant's own policy with the deployment allowlist",
            runtime.rest_transport(rg).policy == rest.rest_policy(rg, NETS),
        )


def part_z() -> None:
    import time as _time

    check(
        "Z-SLEEP",
        "the runtime sleeps with time.sleep by default",
        service.IngestionRuntime.__dataclass_fields__["sleep"].default is _time.sleep,
    )


def main() -> None:
    h1._bound_runaways()
    part_g()
    part_u()
    part_s()
    part_b()
    part_p()
    part_e()
    part_v()
    part_z()
    if FAILURES:
        for failure in FAILURES:
            print(failure)
        print(f"FTF-H012-P3 task proof: {len(FAILURES)} check(s) failed")
        sys.exit(1)
    print("FTF-H012-P3 task proof: all checks passed")


if __name__ == "__main__":
    main()
