"""REST JSON and agent-trace source connector (FTF-H012-P3; FINE_TUNING_FACTORY_RELEASE_1.md
Section 8.1 step 1, Section 65, Section 67.1 "REST JSON/JSONL" and "Agent traces / production
conversations" rows, Section 67.3).

Section 67.1: "Approved endpoint, secret-ref auth, records/cursor paths, allowed parameters" ->
"Bounded pagination/cursors, 429 backoff, version/ETag or content snapshot, cancellation; no
arbitrary scripting"; traces: "one of the above transports + declared trace schema and access grant"
-> "Explicit export of approved fields/time range; no implicit log harvesting or live customer
actions". This module turns one approved `api`, `agent_traces` or `production_conversations` grant
into one immutable JSONL extract, through the shared contract in `source_ingestion.py`:

- The grant is data, never a script. Its endpoint is a fixed URL (no query, fragment or user info);
  its query parameters are a fixed, bounded string map; the records and cursor are named top-level
  fields of each JSON page; the page-size parameter, the cursor parameter and the version header are
  names. Every request is one GET built from those fields; nothing a caller wrote is evaluated.
- Approved fields: a trace grant must name the record fields it exports, and only those leave the
  source (a missing field is `null`, never another field). An `api` grant may name them too.
- Version snapshot (Section 67.1 "version/ETag"): the grant names the header in which the source
  declares the version of the collection it serves (an ETag or a snapshot id). The ingestion pins
  the first page's value; every page read later -- in this step or a resumed one -- must carry
  exactly that value, otherwise the source changed under the export: `source_changed`. A source
  that does not declare one is `snapshot_unstable` (Section 67.1: "if consistency cannot be
  guaranteed, show SNAPSHOT_UNSTABLE and block").
- Pages are the resume unit: a chunk is one page, its position is the cursor that fetches it (None
  for the first), so a resumed step re-reads exactly one page. A cursor the export already followed
  -- in this step or an earlier one -- is a loop: `source_cursor_loop`. At most `MAX_PAGES` pages
  are read per export, across steps: `source_too_many_pages`.
- Backpressure and bounds: a page body is read through a bounded stream (`MAX_PAGE_BYTES`); a 429
  is waited on the step clock (see below), then the step is `blocked` with `source_rate_limited`
  and resumes at `not_before`. A cancel is seen at the next page boundary.
- Every request goes through `source_s3.SourceTransport`: the private boundary's `source` surface
  when one is declared, otherwise FTF-H006 with a policy for exactly the grant's scheme and port, no
  redirects, a private address only inside the deployment's allowlist.

FTF-H012-P4 (Section 67.1 "cancellation", "explicit export of approved fields/time range"):
- Back-off waits on the step clock (`StepClock.wait`), after the 429's stream is closed, never
  inside a request: at most `MAX_STEP_WAIT_S` per wait and `RATE_LIMIT_RETRIES` waits. A longer
  Retry-After ends the step `blocked` with `source_rate_limited` and its seconds
  (`SourceIngestionError.retry_after`), which the step records as `not_before`. A Retry-After
  over `MAX_RETRY_AFTER_S` is `source_retry_after_excessive`, one that is neither delay-seconds
  nor an HTTP-date is `source_retry_after_invalid`: both terminal, never a long block.
- De-duplication on a declared `record_key` (one top-level field, a string or an integer): per
  key, an 8-byte key digest and an 8-byte digest of the exported line. The same key with the same
  content is dropped and counted (`duplicates_dropped`); the same key with other content is
  `source_changed` (the source drifted under the export; neither version is dropped silently).
  At most `MAX_KEY_DIGESTS` keys per export (`dedup_capacity_exceeded`). Without a `record_key`
  nothing is de-duplicated (the pin says `record_key: null`).
- Page cycles: the 8-byte digest of every cursor the export followed, across steps; a cursor
  already followed is `source_cursor_loop`. The one page a resumed step re-reads is the position
  itself, not in the set.
- Both digest sets live in the position (`_RestPosition`) at the start of each page, so a resumed
  step rebuilds exactly the state of the committed watermark.
- Traces (`agent_traces`, `production_conversations`) declare `time_field`, `time_range`
  (`start` < `end`, at most `MAX_TIME_RANGE`; else `trace_time_range_invalid`), the two query
  parameters that send it (`time_params`) and a `trace_schema` (field -> JSON types) covering
  every exported field. Each record must match the schema (`trace_schema_violation`) and fall
  inside the range (`trace_record_outside_range`: the source ignored the filter).
- Cancellation: `cancelled()` is asked before every page; a requested cancel is
  `ingestion_cancelled` at that page boundary.

Errors are content-free `SourceIngestionError` codes; an outage or 5xx is transient (`blocked`,
resumable), anything else is a terminal verdict.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import ssl
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.parse import quote, urlsplit

from packages.security.outbound_guard import OutboundGuardError
from packages.security.privacy_boundary import BoundaryTransportError, PrivacyBoundaryError
from packages.security.security_profile_enforcement import SecurityProfileEnforcementError
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError

from app.datasets.source_ingestion import ExtractChunk, SourceIngestionError, StepClock
from app.datasets.source_s3 import SourceTransport, _refusal

__all__ = [
    "MAX_KEY_DIGESTS",
    "MAX_PAGES",
    "MAX_PAGE_BYTES",
    "MAX_RETRY_AFTER_S",
    "MAX_TIME_RANGE",
    "IngestionCancelledAtPage",
    "REST_SOURCE_TYPES",
    "TRACE_SOURCE_TYPES",
    "RestSnapshot",
    "RestSourceConfig",
    "RestSourceGrant",
    "parse_rest_source_grant",
    "rest_extract_chunks",
    "rest_policy",
    "rest_snapshot_from_json",
    "snapshot_rest_source",
    "validate_rest_source_config",
]

TRACE_SOURCE_TYPES = frozenset({"agent_traces", "production_conversations"})
REST_SOURCE_TYPES = frozenset({"api"}) | TRACE_SOURCE_TYPES
# Whether a connection type must name its approved fields: a trace export always does.
_FIELDS_REQUIRED = {
    source_type: source_type in TRACE_SOURCE_TYPES for source_type in REST_SOURCE_TYPES
}
CONTENT_TYPE = "application/jsonl"
MAX_PAGES = 100_000
MAX_PAGE_BYTES = 16 * 1024**2
MAX_PAGE_SIZE = 1000
MAX_PARAMS = 16
MAX_FIELDS = 256
RATE_LIMIT_RETRIES = 2
# FTF-H012-P4: the longest back-off a source may ask for; beyond it the export fails typed.
MAX_RETRY_AFTER_S = 900.0
# FTF-H012-P4: record keys one export de-duplicates (8 + 8 bytes each in the watermark: at most
# 800,000 bytes, 1,066,668 in base64), and the widest trace time range.
MAX_KEY_DIGESTS = 50_000
MAX_TIME_RANGE = timedelta(days=366)
_DIGEST_BYTES = 8
TRACE_TYPES = frozenset({"string", "integer", "number", "boolean", "object", "array", "null"})
_TIMEOUT_SECONDS = 30.0
_READ_BYTES = 1024**2

_CONFIG_KEYS = frozenset(
    {
        "endpoint",
        "params",
        "records_field",
        "cursor_field",
        "cursor_param",
        "page_size_param",
        "page_size",
        "version_header",
        "auth_header",
        "fields",
    }
)
# FTF-H012-P4: optional for an `api` grant (`record_key` only); a trace grant must carry all four
# trace keys, an `api` grant none of them.
_TRACE_KEYS = frozenset({"time_field", "time_range", "time_params", "trace_schema"})
_OPTIONAL_KEYS = frozenset({"record_key"}) | _TRACE_KEYS
_CREDENTIAL_KEYS = frozenset({"value"})
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{0,63}")
# A record, records or cursor field is one top-level JSON key: no dots, so it never reads as a path.
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_\-]{0,63}")
_HEADER = re.compile(r"[A-Za-z][A-Za-z0-9\-]{0,63}")
# Control-plane TLS ruling (2026-12-02): https with the server verified (the system trust store,
# FTF-H006's default context); plain http never.
HTTPS_PORT = 443
# Hop-by-hop, transport or request headers a grant may not set or read as its version (`accept`
# is the connector's own; a `proxy-*` header would address an intermediary, not the source).
_RESERVED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "cookie",
        "set-cookie",
        "accept",
    }
)
_SHA = re.compile(r"[0-9a-f]{64}")
# A Content-Length the check can compare: ASCII digits only (`str.isdigit` also accepts "²"),
# and short enough that `int()` never refuses it.
_LENGTH = re.compile(r"[0-9]{1,20}")

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Sleep = Callable[[float], None]


@dataclass(frozen=True)
class TraceSpec:
    """A trace grant's declared export scope (FTF-H012-P4): the record time field, the half-open
    time range [start, end) in UTC, the query parameters that send it, and the trace schema."""

    time_field: str
    start: datetime
    end: datetime
    start_param: str
    end_param: str
    schema: tuple[tuple[str, frozenset[str]], ...]

    def pin(self) -> dict[str, object]:
        """What the ingestion pins: the scope, never the schema's wording."""
        return {
            "time_field": self.time_field,
            "start": _instant(self.start),
            "end": _instant(self.end),
        }


@dataclass(frozen=True)
class RestSourceConfig:
    """A connection's checked config: the grant without its credential (FTF-H012-P5-F1)."""

    scheme: str
    host: str
    port: int
    endpoint: str
    params: tuple[tuple[str, str], ...]
    records_field: str
    cursor_field: str
    cursor_param: str
    page_size_param: str | None
    page_size: int
    version_header: str
    auth_header: str
    fields: tuple[str, ...] | None
    record_key: str | None = None
    trace: TraceSpec | None = None


@dataclass(frozen=True)
class RestSourceGrant:
    """One approved REST/trace grant, exactly as the secret manager holds it."""

    scheme: str
    host: str
    port: int
    endpoint: str
    params: tuple[tuple[str, str], ...]
    records_field: str
    cursor_field: str
    cursor_param: str
    page_size_param: str | None
    page_size: int
    version_header: str
    auth_header: str
    fields: tuple[str, ...] | None
    credential: str
    record_key: str | None = None
    trace: TraceSpec | None = None

    def __repr__(self) -> str:  # never print the credential
        return f"RestSourceGrant({self.scheme}://{self.host}:{self.port})"


def _name(value: object) -> str:
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise SourceIngestionError("source_config_invalid")
    return value


def _field(value: object) -> str:
    if not isinstance(value, str) or _FIELD.fullmatch(value) is None:
        raise SourceIngestionError("source_config_invalid")
    return value


def _header(value: object) -> str:
    if (
        not isinstance(value, str)
        or _HEADER.fullmatch(value) is None
        or value.lower() in _RESERVED_HEADERS
        or value.lower().startswith("proxy-")
    ):
        raise SourceIngestionError("source_config_invalid")
    return value.lower()


def _text(value: object, limit: int) -> str:
    if (
        not isinstance(value, str)
        or len(value) > limit
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)
    ):
        raise SourceIngestionError("source_config_invalid")
    return value


def validate_rest_source_config(config: object, *, source_type: str) -> RestSourceConfig:
    """`config` has exactly `endpoint`, `params`, `records_field`, `cursor_field`, `cursor_param`,
    `page_size_param` (or null), `page_size`, `version_header`, `auth_header` and `fields` (a list,
    or null for an `api` grant). Anything else is `source_config_invalid`; nothing in it is
    evaluated. FTF-H012-P5-F1: the API checks a connection's config with this at create, before
    anything is stored; ingestion checks it again through `parse_rest_source_grant`."""
    if not isinstance(config, Mapping) or not _CONFIG_KEYS <= set(config) <= (
        _CONFIG_KEYS | _OPTIONAL_KEYS
    ):
        raise SourceIngestionError("source_config_invalid")
    endpoint = _text(config["endpoint"], 2048)
    if not endpoint.startswith("https://"):
        # https only, spelled exactly (Control-plane TLS ruling): never plain http.
        raise SourceIngestionError("source_config_invalid")
    try:
        parts = urlsplit(endpoint)
        port = parts.port or HTTPS_PORT
    except ValueError:
        raise SourceIngestionError("source_config_invalid") from None
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or "?" in endpoint
        or "#" in endpoint
        or " " in endpoint
    ):
        raise SourceIngestionError("source_config_invalid")
    params = config["params"]
    if not isinstance(params, Mapping) or len(params) > MAX_PARAMS:
        raise SourceIngestionError("source_config_invalid")
    fixed = tuple(sorted((_name(k), _text(v, 512)) for k, v in params.items()))
    page_size_param = config["page_size_param"]
    if page_size_param is not None:
        page_size_param = _name(page_size_param)
    page_size = config["page_size"]
    if type(page_size) is not int or not 1 <= page_size <= MAX_PAGE_SIZE:
        raise SourceIngestionError("source_config_invalid")
    cursor_param = _name(config["cursor_param"])
    names = {k for k, _ in fixed}
    if cursor_param in names or (page_size_param is not None and page_size_param in names):
        raise SourceIngestionError("source_config_invalid")
    if page_size_param == cursor_param:
        raise SourceIngestionError("source_config_invalid")
    fields_required = _FIELDS_REQUIRED.get(source_type)
    if fields_required is None:
        raise SourceIngestionError("source_config_invalid")
    fields = config["fields"]
    if fields is None:
        if fields_required:
            # A trace export names exactly what leaves the source (Section 67.1).
            raise SourceIngestionError("source_config_invalid")
        chosen = None
    else:
        if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_FIELDS:
            raise SourceIngestionError("source_config_invalid")
        chosen = tuple(_field(f) for f in fields)
        if len(set(chosen)) != len(chosen):
            raise SourceIngestionError("source_config_invalid")
    version_header = _header(config["version_header"])
    auth_header = _header(config["auth_header"])
    if len({version_header, auth_header}) != 2:
        raise SourceIngestionError("source_config_invalid")
    record_key = config.get("record_key")
    if record_key is not None:
        record_key = _field(record_key)
    trace = None
    if fields_required:
        if not _TRACE_KEYS <= set(config):
            raise SourceIngestionError("source_config_invalid")
        trace = _trace_spec(config, chosen or (), names | {cursor_param, page_size_param})
    elif _TRACE_KEYS & set(config):
        raise SourceIngestionError("source_config_invalid")
    return RestSourceConfig(
        scheme=parts.scheme,
        host=parts.hostname,
        port=port,
        endpoint=endpoint,
        params=fixed,
        records_field=_field(config["records_field"]),
        cursor_field=_field(config["cursor_field"]),
        cursor_param=cursor_param,
        page_size_param=page_size_param,
        page_size=page_size,
        version_header=version_header,
        auth_header=auth_header,
        fields=chosen,
        record_key=record_key,
        trace=trace,
    )


def parse_rest_source_grant(
    config: object, credential: object, *, source_type: str
) -> RestSourceGrant:
    """`validate_rest_source_config` and the connection's stored secret (a JSON object with exactly
    `value`, the auth header's value). Anything else is `source_config_invalid`."""
    checked = validate_rest_source_config(config, source_type=source_type)
    try:
        secret = json.loads(credential) if isinstance(credential, str) else None
    except ValueError:
        secret = None
    if not isinstance(secret, dict) or set(secret) != _CREDENTIAL_KEYS:
        raise SourceIngestionError("source_config_invalid")
    value = _text(secret["value"], 4096)
    try:
        # An HTTP header value travels as latin-1: anything else cannot be sent at all.
        value.encode("latin-1")
    except UnicodeEncodeError:
        raise SourceIngestionError("source_config_invalid") from None
    if not value:
        raise SourceIngestionError("source_config_invalid")
    return RestSourceGrant(
        scheme=checked.scheme,
        host=checked.host,
        port=checked.port,
        endpoint=checked.endpoint,
        params=checked.params,
        records_field=checked.records_field,
        cursor_field=checked.cursor_field,
        cursor_param=checked.cursor_param,
        page_size_param=checked.page_size_param,
        page_size=checked.page_size,
        version_header=checked.version_header,
        auth_header=checked.auth_header,
        fields=checked.fields,
        credential=value,
        record_key=checked.record_key,
        trace=checked.trace,
    )


def _instant(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _utc(value: object) -> datetime | None:
    """An RFC 3339 instant with an offset, in UTC; None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.utcoffset() is None:
        return None
    return moment.astimezone(UTC)


def _trace_spec(config: Mapping, exported: tuple[str, ...], taken: set) -> TraceSpec:
    time_field = _field(config["time_field"])
    window = config["time_range"]
    if not isinstance(window, Mapping) or set(window) != {"start", "end"}:
        raise SourceIngestionError("trace_time_range_invalid")
    start, end = _utc(window["start"]), _utc(window["end"])
    if start is None or end is None or not start < end or end - start > MAX_TIME_RANGE:
        raise SourceIngestionError("trace_time_range_invalid")
    sent = config["time_params"]
    if not isinstance(sent, Mapping) or set(sent) != {"start", "end"}:
        raise SourceIngestionError("source_config_invalid")
    start_param, end_param = _name(sent["start"]), _name(sent["end"])
    if start_param == end_param or {start_param, end_param} & taken:
        raise SourceIngestionError("source_config_invalid")
    declared = config["trace_schema"]
    # Every exported field (at most MAX_FIELDS) and the time field.
    if not isinstance(declared, Mapping) or not 1 <= len(declared) <= MAX_FIELDS + 1:
        raise SourceIngestionError("source_config_invalid")
    schema: dict[str, frozenset[str]] = {}
    for name, kinds in declared.items():
        listed = [kinds] if isinstance(kinds, str) else kinds
        if (
            not isinstance(listed, list)
            or not 1 <= len(listed) <= len(TRACE_TYPES)
            or not all(isinstance(k, str) and k in TRACE_TYPES for k in listed)
        ):
            raise SourceIngestionError("source_config_invalid")
        schema[_field(name)] = frozenset(listed)
    # The schema declares everything that leaves the source, and the time field as a string.
    if not set(exported) <= set(schema) or schema.get(time_field) != frozenset({"string"}):
        raise SourceIngestionError("source_config_invalid")
    return TraceSpec(
        time_field=time_field,
        start=start,
        end=end,
        start_param=start_param,
        end_param=end_param,
        schema=tuple(sorted(schema.items())),
    )


def rest_policy(grant: RestSourceGrant, private_networks: tuple[Network, ...]) -> ConnectionPolicy:
    """FTF-H006 policy for one grant without a declared boundary: https only (the FTF-H006
    default, pinned by G-POLICY), the grant's own port, no redirects, a private address only
    inside a deployment-allowlisted network."""
    return ConnectionPolicy(
        name="dataset_source_ingestion",
        allowed_ports=frozenset({grant.port}),
        explicit_private_allowlist=private_networks,
    )


def _url(grant: RestSourceGrant, cursor: str | None) -> str:
    query = list(grant.params)
    if grant.page_size_param is not None:
        query.append((grant.page_size_param, str(grant.page_size)))
    if grant.trace is not None:
        query.append((grant.trace.start_param, _instant(grant.trace.start)))
        query.append((grant.trace.end_param, _instant(grant.trace.end)))
    if cursor is not None:
        query.append((grant.cursor_param, cursor))
    if not query:
        return grant.endpoint
    return (
        grant.endpoint
        + "?"
        + "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in query)
    )


@dataclass(frozen=True)
class _Page:
    version: str
    records: list[dict[str, object]]
    cursor: str | None


def _status_verdict(status: int) -> SourceIngestionError:
    if status in (401, 403):
        return SourceIngestionError("source_access_denied")
    if status in (404, 410):
        # The collection, or the cursor into it, no longer exists.
        return SourceIngestionError("source_changed")
    if status == 429:
        return SourceIngestionError("source_rate_limited", transient=True)
    if 500 <= status <= 599:
        return SourceIngestionError("source_unavailable", transient=True)
    return SourceIngestionError("source_unexpected_response")


_DELAY = re.compile(r"[0-9]{1,10}")


def _retry_after(value: str | None, now: datetime) -> float:
    """The seconds a 429 asks for (RFC 9110: delay-seconds or an HTTP-date; 1 s when absent).
    Anything else is `source_retry_after_invalid`; more than `MAX_RETRY_AFTER_S` is
    `source_retry_after_excessive` -- both terminal, so a hostile value never parks the export."""
    if value is None:
        return 1.0
    text = value.strip()
    if _DELAY.fullmatch(text):
        seconds = float(int(text))
    else:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            raise SourceIngestionError("source_retry_after_invalid") from None
        if moment.tzinfo is None:
            raise SourceIngestionError("source_retry_after_invalid")
        seconds = max(0.0, (moment - now).total_seconds())
    if seconds > MAX_RETRY_AFTER_S:
        raise SourceIngestionError("source_retry_after_excessive")
    return seconds


class IngestionCancelledAtPage(SourceIngestionError):
    """A cancel requested while the export ran, seen at a page boundary (FTF-H012-P4)."""

    def __init__(self) -> None:
        super().__init__("ingestion_cancelled")


class _RateLimited(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(seconds)
        self.seconds = seconds


def _fetch_page(
    grant: RestSourceGrant,
    cursor: str | None,
    transport: SourceTransport,
    step: StepClock,
    now: Callable[[], datetime],
) -> _Page:
    url = _url(grant, cursor)
    headers = {grant.auth_header: grant.credential, "accept": "application/json"}
    retries = 0
    while True:
        try:
            return _request_page(grant, url, headers, transport, now)
        except _RateLimited as limited:
            # The 429's stream is closed: the wait is on the step's clock, between requests.
            if retries < RATE_LIMIT_RETRIES and step.wait(limited.seconds):
                retries += 1
                continue
            raise SourceIngestionError(
                "source_rate_limited", transient=True, retry_after=limited.seconds
            ) from None


def _request_page(
    grant: RestSourceGrant,
    url: str,
    headers: dict[str, str],
    transport: SourceTransport,
    now: Callable[[], datetime],
) -> _Page:
    try:
        stream = transport.open(url, headers)
    except OutboundGuardError as exc:
        if isinstance(exc.__cause__, ssl.SSLCertVerificationError):
            # A certificate the trust store does not verify: a verdict, never retried.
            raise SourceIngestionError("source_tls_unverified") from None
        raise _refusal(exc) from None
    except (
        OutboundPolicyError,
        PrivacyBoundaryError,
        SecurityProfileEnforcementError,
        OSError,
        # A malformed answer (status line, header line, header count) is the source's
        # outage, never an unhandled error that would leave the step leased.
        HTTPException,
    ) as exc:
        raise _refusal(exc) from None
    try:
        if stream.status == 429:
            raise _RateLimited(_retry_after(stream.header("retry-after"), now()))
        if stream.status != 200:
            raise _status_verdict(stream.status)
        version = stream.header(grant.version_header)
        body = bytearray()
        while True:
            try:
                data = stream.read(_READ_BYTES)
            except (OSError, HTTPException, BoundaryTransportError):
                raise SourceIngestionError("source_truncated", transient=True) from None
            if not data:
                break
            body += data
            if len(body) > MAX_PAGE_BYTES:
                raise SourceIngestionError("source_page_too_large")
        # A connection dropped mid-body can end the stream quietly: the declared length is the
        # check that the page arrived whole (a cut body is an outage, not a contract change).
        declared = stream.header("content-length")
        if declared is not None and (
            _LENGTH.fullmatch(declared) is None or int(declared) != len(body)
        ):
            raise SourceIngestionError("source_truncated", transient=True)
    finally:
        stream.close()
    return _page(grant, version, bytes(body))


def _page(grant: RestSourceGrant, version: str | None, body: bytes) -> _Page:
    if not version or version.isspace():
        raise SourceIngestionError("snapshot_unstable")
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SourceIngestionError("source_contract_unknown") from None
    if not isinstance(document, dict):
        raise SourceIngestionError("source_contract_unknown")
    records = document.get(grant.records_field)
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise SourceIngestionError("source_contract_unknown")
    cursor = document.get(grant.cursor_field)
    if cursor is None or cursor == "":
        following = None
    elif isinstance(cursor, str) and len(cursor) <= 2048:
        following = cursor
    elif type(cursor) is int:
        following = str(cursor)
    else:
        raise SourceIngestionError("source_contract_unknown")
    return _Page(version=version, records=records, cursor=following)


def _line(grant: RestSourceGrant, record: dict[str, object]) -> bytes:
    exported = record if grant.fields is None else {f: record.get(f) for f in grant.fields}
    try:
        text = json.dumps(
            exported, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    except ValueError:
        raise SourceIngestionError("source_contract_unknown") from None
    return text.encode("utf-8") + b"\n"


@dataclass(frozen=True)
class RestSnapshot:
    """The pinned version of the collection. `document` is stored; its SHA-256 is the manifest
    digest the ingestion records. `first_page_records` is what the source served on page one (the
    full count is known only when the export completes, Section 67.1).

    FTF-H012-P4: the pin also states the export's de-duplication (`record_key`, null for none)
    and, for a trace, its time scope; every step's grant must still say the same
    (`source_config_changed`). A pin stored before FTF-H012-P4 has neither and means neither."""

    version: str
    first_page_records: int
    captured_at: str
    record_key: str | None = None
    trace: dict[str, object] | None = None
    legacy: bool = False

    def to_json(self) -> dict[str, object]:
        document: dict[str, object] = {
            "version": self.version,
            "first_page_records": self.first_page_records,
            "content_type": CONTENT_TYPE,
        }
        if not self.legacy:
            document["record_key"] = self.record_key
            document["trace"] = self.trace
        return document

    @property
    def manifest_sha256(self) -> str:
        return _digest(self.to_json())

    def check(self, grant: RestSourceGrant) -> None:
        """The grant a step reads must still declare what the export pinned."""
        trace = None if grant.trace is None else grant.trace.pin()
        if grant.record_key != self.record_key or trace != self.trace:
            raise SourceIngestionError("source_config_changed")


def _digest(document: object) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


_PIN_KEYS = frozenset({"version", "first_page_records", "content_type"})


def rest_snapshot_from_json(document: object, sha256: str, captured_at: str) -> RestSnapshot:
    """Reloads a stored pin; anything but exactly what was stored is `snapshot_invalid`."""
    if (
        not isinstance(document, dict)
        or set(document) not in (_PIN_KEYS, _PIN_KEYS | {"record_key", "trace"})
        or not isinstance(document["version"], str)
        or not document["version"]
        or type(document["first_page_records"]) is not int
        or document["first_page_records"] < 1
        or not isinstance(sha256, str)
        or _SHA.fullmatch(sha256) is None
        or not hmac.compare_digest(_digest(document), sha256)
    ):
        raise SourceIngestionError("snapshot_invalid")
    legacy = "record_key" not in document
    record_key, trace = document.get("record_key"), document.get("trace")
    if record_key is not None and (
        not isinstance(record_key, str) or _FIELD.fullmatch(record_key) is None
    ):
        raise SourceIngestionError("snapshot_invalid")
    if trace is not None and (
        not isinstance(trace, dict) or set(trace) != {"time_field", "start", "end"}
    ):
        raise SourceIngestionError("snapshot_invalid")
    snapshot = RestSnapshot(
        version=document["version"],
        first_page_records=document["first_page_records"],
        captured_at=captured_at,
        record_key=record_key,
        trace=trace,
        legacy=legacy,
    )
    if snapshot.to_json() != document:  # e.g. another content type
        raise SourceIngestionError("snapshot_invalid")
    return snapshot


def snapshot_rest_source(
    grant: RestSourceGrant,
    transport: SourceTransport,
    *,
    sleep: Sleep = time.sleep,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    step: StepClock | None = None,
) -> RestSnapshot:
    """Pins the collection's declared version from its first page, with the export's declared
    de-duplication and trace scope. A first page that breaks the trace scope is refused here."""
    page = _fetch_page(grant, None, transport, step or StepClock(sleep=sleep), clock)
    if not page.records:
        raise SourceIngestionError("source_empty")
    for record in page.records:
        _check_trace(grant, record)
    return RestSnapshot(
        version=page.version,
        first_page_records=len(page.records),
        captured_at=clock().isoformat(),
        record_key=grant.record_key,
        trace=None if grant.trace is None else grant.trace.pin(),
    )


def _conforms(value: object, kinds: frozenset[str]) -> bool:
    """A JSON value is one of the declared JSON types (an integer is also a number)."""
    if value is None:
        return "null" in kinds
    if isinstance(value, bool):
        return "boolean" in kinds
    if isinstance(value, int):
        return "integer" in kinds or "number" in kinds
    if isinstance(value, float):
        return "number" in kinds
    if isinstance(value, str):
        return "string" in kinds
    if isinstance(value, list):
        return "array" in kinds
    return "object" in kinds


def _check_trace(grant: RestSourceGrant, record: dict[str, object]) -> None:
    """A trace record matches the declared schema and lies in the declared range."""
    trace = grant.trace
    if trace is None:
        return
    for name, kinds in trace.schema:
        if name not in record or not _conforms(record[name], kinds):
            raise SourceIngestionError("trace_schema_violation")
    moment = _utc(record[trace.time_field])
    if moment is None:
        raise SourceIngestionError("trace_schema_violation")
    if not trace.start <= moment < trace.end:
        raise SourceIngestionError("trace_record_outside_range")


def _short(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()[:_DIGEST_BYTES]


class _RestPosition:
    """Where a page starts: its cursor and the export's de-duplication state before it. The digest
    buffers are shared and append-only, so a position keeps only its lengths and is serialized
    when a watermark is committed (`to_json`)."""

    __slots__ = ("cursor", "dropped", "_keys", "_keys_n", "_pages", "_pages_n")

    def __init__(self, cursor: str | None, dropped: int, keys: bytearray, pages: bytearray) -> None:
        self.cursor, self.dropped = cursor, dropped
        self._keys, self._keys_n = keys, len(keys)
        self._pages, self._pages_n = pages, len(pages)

    def to_json(self) -> dict[str, object]:
        return {
            "cursor": self.cursor,
            "duplicates_dropped": self.dropped,
            "keys": base64.b64encode(bytes(self._keys[: self._keys_n])).decode("ascii"),
            "pages": base64.b64encode(bytes(self._pages[: self._pages_n])).decode("ascii"),
        }


_POSITION_KEYS = frozenset({"cursor", "duplicates_dropped", "keys", "pages"})


def _state(position: object) -> tuple[str | None, int, bytearray, bytearray]:
    """A committed position: None (the first page), a pre-FTF-H012-P4 cursor string, or the
    `_RestPosition` document. Anything else is `watermark_invalid`."""
    if position is None or isinstance(position, str):
        return position, 0, bytearray(), bytearray()
    if isinstance(position, _RestPosition):
        position = position.to_json()
    if not isinstance(position, dict) or set(position) != _POSITION_KEYS:
        raise SourceIngestionError("watermark_invalid")
    cursor, dropped = position["cursor"], position["duplicates_dropped"]
    try:
        keys = bytearray(base64.b64decode(position["keys"], validate=True))
        pages = bytearray(base64.b64decode(position["pages"], validate=True))
    except (TypeError, ValueError):
        raise SourceIngestionError("watermark_invalid") from None
    if (
        (cursor is not None and not isinstance(cursor, str))
        or type(dropped) is not int
        or dropped < 0
        or len(keys) % (2 * _DIGEST_BYTES)
        or len(keys) > MAX_KEY_DIGESTS * 2 * _DIGEST_BYTES
        or len(pages) % _DIGEST_BYTES
        or len(pages) > MAX_PAGES * _DIGEST_BYTES
    ):
        raise SourceIngestionError("watermark_invalid")
    return cursor, dropped, keys, pages


def duplicates_dropped(position: object) -> int:
    """The records a REST export dropped as exact duplicates before the committed `position`
    (0 for none). The whole export's count is the watermark's `duplicates_total` once it ends."""
    if isinstance(position, dict) and type(position.get("duplicates_dropped")) is int:
        return int(position["duplicates_dropped"])
    return 0


def rest_extract_chunks(
    grant: RestSourceGrant,
    snapshot: RestSnapshot,
    transport: SourceTransport,
    position: object,
    *,
    sleep: Sleep = time.sleep,
    step: StepClock | None = None,
    cancelled: Callable[[], bool] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    on_end: Callable[[int], None] = lambda _dropped: None,
) -> Iterator[ExtractChunk]:
    """The extract from the page `position` fetches (the first page for None), one page per
    chunk; each page must carry the pinned version. Duplicates of a declared record key are
    dropped (same content) or refused (other content); a cursor already followed is a loop."""
    snapshot.check(grant)
    cursor, dropped, keys, pages = _state(position)
    seen = {
        bytes(keys[i : i + _DIGEST_BYTES]): bytes(keys[i + _DIGEST_BYTES : i + 2 * _DIGEST_BYTES])
        for i in range(0, len(keys), 2 * _DIGEST_BYTES)
    }
    followed = {bytes(pages[i : i + _DIGEST_BYTES]) for i in range(0, len(pages), _DIGEST_BYTES)}
    clock_ = step or StepClock(sleep=sleep)
    # Bounded: every page after the first counts against MAX_PAGES (across steps) below.
    while True:
        if cancelled is not None and cancelled():
            raise IngestionCancelledAtPage()
        at = _RestPosition(cursor, dropped, keys, pages)
        page = _fetch_page(grant, cursor, transport, clock_, clock)
        if not hmac.compare_digest(page.version.encode(), snapshot.version.encode()):
            raise SourceIngestionError("source_changed")
        lines = []
        for record in page.records:
            _check_trace(grant, record)
            line = _line(grant, record)
            if grant.record_key is not None:
                key = record.get(grant.record_key)
                if isinstance(key, bool) or not isinstance(key, str | int):
                    raise SourceIngestionError("source_contract_unknown")
                key_digest = _short(json.dumps(key).encode("utf-8"))
                content = _short(line)
                earlier = seen.get(key_digest)
                if earlier is not None:
                    if not hmac.compare_digest(earlier, content):
                        raise SourceIngestionError("source_changed")
                    dropped += 1
                    continue
                if len(seen) >= MAX_KEY_DIGESTS:
                    raise SourceIngestionError("dedup_capacity_exceeded")
                seen[key_digest] = content
                keys += key_digest + content
            lines.append(line)
        data = b"".join(lines)
        if data:
            yield ExtractChunk(data, at)
        if page.cursor is None:
            # The export ended: its whole dropped count (`on_end`), recorded with `done`.
            on_end(dropped)
            return
        following = _short(page.cursor.encode("utf-8"))
        if following in followed or page.cursor == cursor:
            raise SourceIngestionError("source_cursor_loop")
        if cursor is not None:
            if len(followed) >= MAX_PAGES - 2:
                # At most MAX_PAGES pages per export, across steps (`followed` holds every
                # cursor before this page but the first page's None): the next would be one more.
                raise SourceIngestionError("source_too_many_pages")
            here = _short(cursor.encode("utf-8"))
            followed.add(here)
            pages += here
        cursor = page.cursor
