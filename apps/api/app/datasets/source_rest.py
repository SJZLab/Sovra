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
  in the same step is a loop: `source_cursor_loop`. At most `MAX_PAGES` pages are read per export.
- Backpressure and bounds: a page body is read through a bounded stream (`MAX_PAGE_BYTES`); a 429
  is retried after the source's own Retry-After (at most `MAX_RETRY_SECONDS`, `RATE_LIMIT_RETRIES`
  times), then the step is `blocked` with `source_rate_limited` and resumes later. Cancellation is a
  step boundary: nothing runs between steps.
- Every request goes through `source_s3.SourceTransport`: the private boundary's `source` surface
  when one is declared, otherwise FTF-H006 with a policy for exactly the grant's scheme and port, no
  redirects, a private address only inside the deployment's allowlist.

Errors are content-free `SourceIngestionError` codes; an outage or 5xx is transient (`blocked`,
resumable), anything else is a terminal verdict.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import ssl
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from urllib.parse import quote, urlsplit

from packages.security.outbound_guard import OutboundGuardError
from packages.security.privacy_boundary import BoundaryTransportError, PrivacyBoundaryError
from packages.security.security_profile_enforcement import SecurityProfileEnforcementError
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError

from app.datasets.source_ingestion import ExtractChunk, SourceIngestionError
from app.datasets.source_s3 import SourceTransport, _refusal

__all__ = [
    "MAX_PAGES",
    "MAX_PAGE_BYTES",
    "REST_SOURCE_TYPES",
    "TRACE_SOURCE_TYPES",
    "RestSnapshot",
    "RestSourceGrant",
    "parse_rest_source_grant",
    "rest_extract_chunks",
    "rest_policy",
    "rest_snapshot_from_json",
    "snapshot_rest_source",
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
MAX_RETRY_SECONDS = 5.0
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


def parse_rest_source_grant(
    config: object, credential: object, *, source_type: str
) -> RestSourceGrant:
    """`config` has exactly `endpoint`, `params`, `records_field`, `cursor_field`, `cursor_param`,
    `page_size_param` (or null), `page_size`, `version_header`, `auth_header` and `fields` (a list,
    or null for an `api` grant); `credential` is a JSON object with exactly `value` (the auth
    header's value). Anything else is `source_config_invalid`; nothing in either is evaluated."""
    if not isinstance(config, Mapping) or set(config) != _CONFIG_KEYS:
        raise SourceIngestionError("source_config_invalid")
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
    return RestSourceGrant(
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
        credential=value,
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


def _retry_after(value: str | None) -> float:
    try:
        seconds = float(value) if value is not None else 1.0
    except ValueError:
        seconds = 1.0
    if seconds != seconds:  # NaN
        seconds = 1.0
    return max(0.0, min(seconds, MAX_RETRY_SECONDS))


def _fetch_page(
    grant: RestSourceGrant, cursor: str | None, transport: SourceTransport, sleep: Sleep
) -> _Page:
    url = _url(grant, cursor)
    headers = {grant.auth_header: grant.credential, "accept": "application/json"}
    for attempt in range(RATE_LIMIT_RETRIES + 1):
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
            if stream.status == 429 and attempt < RATE_LIMIT_RETRIES:
                wait = _retry_after(stream.header("retry-after"))
                stream.close()
                sleep(wait)
                continue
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
    raise AssertionError("unreachable")  # pragma: no cover


def _page(grant: RestSourceGrant, version: str | None, body: bytes) -> _Page:
    if not version or not version.strip():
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
    full count is known only when the export completes, Section 67.1)."""

    version: str
    first_page_records: int
    captured_at: str

    def to_json(self) -> dict[str, object]:
        return {
            "version": self.version,
            "first_page_records": self.first_page_records,
            "content_type": CONTENT_TYPE,
        }

    @property
    def manifest_sha256(self) -> str:
        return _digest(self.to_json())


def _digest(document: object) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def rest_snapshot_from_json(document: object, sha256: str, captured_at: str) -> RestSnapshot:
    """Reloads a stored pin; anything but exactly what was stored is `snapshot_invalid`."""
    if (
        not isinstance(document, dict)
        or set(document) != {"version", "first_page_records", "content_type"}
        or not isinstance(document["version"], str)
        or not document["version"]
        or type(document["first_page_records"]) is not int
        or document["first_page_records"] < 1
        or not isinstance(sha256, str)
        or _SHA.fullmatch(sha256) is None
        or not hmac.compare_digest(_digest(document), sha256)
    ):
        raise SourceIngestionError("snapshot_invalid")
    snapshot = RestSnapshot(
        version=document["version"],
        first_page_records=document["first_page_records"],
        captured_at=captured_at,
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
) -> RestSnapshot:
    """Pins the collection's declared version from its first page."""
    page = _fetch_page(grant, None, transport, sleep)
    if not page.records:
        raise SourceIngestionError("source_empty")
    return RestSnapshot(
        version=page.version, first_page_records=len(page.records), captured_at=clock().isoformat()
    )


def rest_extract_chunks(
    grant: RestSourceGrant,
    snapshot: RestSnapshot,
    transport: SourceTransport,
    position: object,
    *,
    sleep: Sleep = time.sleep,
) -> Iterator[ExtractChunk]:
    """The extract from the page `position` fetches (None: the first page), one page per chunk;
    each page must carry the pinned version."""
    if position is not None and not isinstance(position, str):
        raise SourceIngestionError("watermark_invalid")
    cursor = position
    seen: set[str] = set()
    for _ in range(MAX_PAGES):
        page = _fetch_page(grant, cursor, transport, sleep)
        if not hmac.compare_digest(page.version.encode(), snapshot.version.encode()):
            raise SourceIngestionError("source_changed")
        data = b"".join(_line(grant, record) for record in page.records)
        if data:
            yield ExtractChunk(data, cursor)
        if page.cursor is None:
            return
        if page.cursor in seen or page.cursor == cursor:
            raise SourceIngestionError("source_cursor_loop")
        if cursor is not None:
            seen.add(cursor)
        cursor = page.cursor
    raise SourceIngestionError("source_too_many_pages")
