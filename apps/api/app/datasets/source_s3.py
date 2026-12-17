"""S3-compatible source connector (FTF-H012-P1; FINE_TUNING_FACTORY_RELEASE_1.md Section 67.1:
"Approved endpoint/region/bucket/prefix/role, object versions -- Paginated bounded list, exact
version manifest, ETag not treated as universal SHA-256").

What the grant names is all that is read. A `s3`/`minio` `DatasetSourceConnection` stores its
endpoint, region, bucket and prefix as `connection_config` and its access key pair as `credential`,
both in the secret manager (FTF-0500); the connection's config cannot be edited after creation, so
the approved bucket and prefix are fixed for the grant's life. `parse_s3_source_grant` accepts
exactly those fields and nothing else -- there is no request-time bucket, prefix, key or URL.

`snapshot_s3_source` lists every object version under the grant's prefix through FTF-0500B's
certified `validate_and_preview_s3_minio_source` (every one of its checks applies: a root prefix,
a key outside the prefix, a listing that changed between pages, versioning disabled, a duplicate
or a cycled page, a malformed answer). The snapshot is the latest live version of every key, each
pinned by its exact `VersionId`, size and ETag. The ETag is carried as the version's identity on
the wire, never as a content digest: the extract's SHA-256 is computed from the bytes stored in
the Factory (`dataset_source_ingestion_service`).

`s3_extract_chunks` reads only those pinned versions, as bounded HTTP Range windows of at most
`WINDOW_BYTES`, each sent with `versionId=` (no `If-Match`: SeaweedFS 3.99, the repository's pinned
S3 stand-in, answers 412 to If-Match on a versioned bucket even for the right ETag), and each answer
must name the pinned ETag, the pinned version id when it names one, the same total size and exactly
the requested range. A server that ignored `versionId` and served another version is caught by its
ETag or version id, a deleted or replaced version is
`source_changed` (drift is refused, never silently mixed), a body that ends early is
`source_truncated`, an outage is `source_unavailable` (both transient). Several objects become
one JSONL extract only when every one of them is JSONL; a newline is inserted between two shards
only when the first does not already end with one. Positions are `[object index, byte offset]`, so
a resumed ingestion re-reads exactly from the next byte.

Every request goes through `SourceTransport`: with a declared private boundary
(`SOVRA_PRIVATE_BOUNDARY`) through `boundary_fetch` / `open_boundary_stream` on the `source`
surface, which refuses any endpoint the boundary does not declare there; without one through
FTF-H006 `guarded_fetch` / `guarded_stream_fetch` with a per-grant policy (only the grant's own
port, no redirects, private networks only when the deployment allowlists them).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Protocol
from urllib.parse import urlsplit

from packages.security.outbound_guard import (
    FETCH_BODY_S,
    HEADER_DEADLINE_S,
    BodyBudget,
    GuardedResponse,
    OutboundGuardError,
    guarded_fetch,
    guarded_stream_fetch,
)
from packages.security.privacy_boundary import (
    BoundaryDeadlineError,
    BoundaryTransportError,
    DestinationOutsideBoundaryError,
    PrivacyBoundaryError,
    PrivateBoundary,
    ResolvedOutsideBoundaryError,
    boundary_fetch,
    boundary_profiles,
    open_boundary_stream,
)
from packages.security.security_profile_enforcement import (
    RouteBlockedByProfileError,
    RouteNotAuthorizedError,
    SecurityProfileEnforcementError,
)
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError

from app.datasets.direct_object_storage_upload import XLSX_CONTENT_TYPE
from app.datasets.s3_minio_source_validation_metadata_preview import (
    CrossTenantPrefixError,
    DuplicateObjectVersionError,
    OverlyBroadGrantError,
    S3MinioSourceConfig,
    S3MinioSourceValidationError,
    SourceChangedDuringListingError,
    SourceUnavailableError,
    VersioningDisabledError,
    validate_and_preview_s3_minio_source,
)
from app.datasets.source_ingestion import (
    MAX_EXTRACT_BYTES,
    SOURCE_MIN_RATE_BPS,
    SOURCE_RATE_WINDOW_S,
    ExtractChunk,
    SourceIngestionError,
    StepClock,
)
from app.services.storage_semantics_client import (
    S3Credentials,
    S3Endpoint,
    _uri_encode_path,
    sign_request,
)

__all__ = [
    "MAX_SNAPSHOT_VERSIONS",
    "S3_SOURCE_TYPES",
    "WINDOW_BYTES",
    "S3ObjectPin",
    "S3SourceGrant",
    "S3Snapshot",
    "SourceTransport",
    "parse_s3_source_grant",
    "s3_extract_chunks",
    "snapshot_from_json",
    "snapshot_s3_source",
    "source_policy",
    "validate_s3_source_config",
]

S3_SOURCE_TYPES = ("s3", "minio")
# Bounded list (Section 67.1): every version listed under the prefix counts, old ones included.
MAX_SNAPSHOT_VERSIONS = 10_000
_PAGE_SIZE = 1000
WINDOW_BYTES = 8 * 1024**2
_READ_BYTES = 1024**2
_TIMEOUT_SECONDS = 30.0
_CONFIG_KEYS = frozenset({"endpoint", "region", "bucket", "prefix"})
_CREDENTIAL_KEYS = frozenset({"access_key_id", "secret_access_key"})
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]")
_REGION = re.compile(r"[a-z0-9][a-z0-9\-]{0,31}")
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_JSONL = "application/jsonl"
_TYPE_BY_SUFFIX = {
    ".jsonl": _JSONL,
    ".ndjson": _JSONL,
    ".json": "application/json",
    ".csv": "text/csv",
    ".xlsx": XLSX_CONTENT_TYPE,
}
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class S3SourceGrant:
    endpoint: S3Endpoint
    credentials: S3Credentials
    bucket: str
    prefix: str


def _text(value: object, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise SourceIngestionError("source_config_invalid")
    if pattern is not None and pattern.fullmatch(value) is None:
        raise SourceIngestionError("source_config_invalid")
    return value


def validate_s3_source_config(config: object) -> tuple[S3Endpoint, str, str]:
    """The grant's own endpoint/region/bucket/prefix (exactly those keys) as `(endpoint, bucket,
    prefix)`. Anything else is `source_config_invalid`: an endpoint with a path, query, fragment or
    user info, a root or traversing prefix, an unknown key. FTF-H012-P5-F1: the API checks a
    connection's config with this at create, before anything is stored; ingestion checks it again
    through `parse_s3_source_grant`."""
    if not isinstance(config, Mapping) or set(config) != _CONFIG_KEYS:
        raise SourceIngestionError("source_config_invalid")
    try:
        # A malformed URL (an unclosed IPv6 bracket) is refused, never a bare ValueError.
        parts = urlsplit(_text(config["endpoint"]))
    except ValueError:
        raise SourceIngestionError("source_config_invalid") from None
    default_port = _DEFAULT_PORTS.get(parts.scheme)
    if (
        default_port is None
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise SourceIngestionError("source_config_invalid")
    try:
        explicit = parts.port
    except ValueError:
        raise SourceIngestionError("source_config_invalid") from None
    if explicit == 0:
        # An explicit `:0` is not "the default port".
        raise SourceIngestionError("source_config_invalid")
    port = explicit or default_port
    prefix = _text(config["prefix"])
    # Never the bucket root and never a traversal: `_text` already refused a blank prefix.
    if prefix.startswith("/") or ".." in prefix.split("/"):
        raise SourceIngestionError("source_config_invalid")
    endpoint = S3Endpoint(parts.scheme, parts.hostname, port, _text(config["region"], _REGION))
    return endpoint, _text(config["bucket"], _BUCKET), prefix


def parse_s3_source_grant(config: object, credential: object) -> S3SourceGrant:
    """`validate_s3_source_config` and its key pair (a JSON object with exactly `access_key_id`
    and `secret_access_key`). Anything else is `source_config_invalid`."""
    endpoint, bucket, prefix = validate_s3_source_config(config)
    try:
        secret = json.loads(credential) if isinstance(credential, str) else None
    except ValueError:
        secret = None
    if not isinstance(secret, dict) or set(secret) != _CREDENTIAL_KEYS:
        raise SourceIngestionError("source_config_invalid")
    return S3SourceGrant(
        endpoint=endpoint,
        credentials=S3Credentials(
            _text(secret["access_key_id"]), _text(secret["secret_access_key"])
        ),
        bucket=bucket,
        prefix=prefix,
    )


def source_policy(
    grant: S3SourceGrant,
    private_networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> ConnectionPolicy:
    """FTF-H006 policy for one grant without a declared boundary: only the grant's own scheme and
    port, no redirects, and a private address only inside a deployment-allowlisted network (a
    cloud-metadata address is refused by H006 regardless)."""
    return ConnectionPolicy(
        name="dataset_source_ingestion",
        allowed_schemes=frozenset({grant.endpoint.scheme}),
        allowed_ports=frozenset({grant.endpoint.port}),
        explicit_private_allowlist=private_networks,
    )


class _Stream(Protocol):
    status: int

    def header(self, name: str) -> str | None: ...

    def read(self, size: int) -> bytes: ...

    def close(self) -> None: ...


class _GuardedStream:
    def __init__(self, response: Any) -> None:
        self._response = response
        self.status: int = response.status
        self._headers = {name.lower(): value for name, value in response.headers.items()}

    def header(self, name: str) -> str | None:
        return self._headers.get(name)

    def read(self, size: int) -> bytes:
        reader = getattr(self._response, "read_chunk", None) or self._response.read
        try:
            return bytes(reader(size))
        except BoundaryDeadlineError:
            raise _too_slow() from None
        except OutboundGuardError as exc:
            if exc.deadline_expired:
                raise _too_slow() from None
            raise

    def close(self) -> None:
        self._response.close()


def _too_slow() -> SourceIngestionError:
    """The source answered below the floor or past the step's time (FTF-H012-P3-F1)."""
    return SourceIngestionError("source_too_slow", transient=True)


class SourceTransport:
    """Every source request of an ingestion: through the declared private boundary's `source`
    surface when one is set, otherwise through FTF-H006 with `policy`.

    Every request is bounded by the step's `clock` (FTF-H012-P3-F1): its header phase by the
    smaller of the guard's HEADER_DEADLINE_S and the step's time left, and its body by the
    step's time left -- streamed bodies (S3 windows, REST pages) also by the
    SOURCE_MIN_RATE_BPS floor. A request past either is `source_too_slow` (transient)."""

    def __init__(
        self,
        policy: ConnectionPolicy,
        boundary: PrivateBoundary | None,
        clock: StepClock | None = None,
    ) -> None:
        self.policy = policy
        self.boundary = boundary
        self.clock = clock if clock is not None else StepClock()

    def _deadline(self) -> tuple[float, float]:
        left = self.clock.require()
        return min(HEADER_DEADLINE_S, left), left

    def fetch(
        self,
        url: str,
        policy: ConnectionPolicy,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        timeout: float = _TIMEOUT_SECONDS,
    ) -> GuardedResponse:
        """The `fetch` FTF-0500B's listing calls (one bounded listing page)."""
        deadline, left = self._deadline()
        body = BodyBudget(total_s=min(FETCH_BODY_S, left))
        try:
            if self.boundary is None:
                return guarded_fetch(
                    url,
                    policy,
                    method=method,
                    headers=headers,
                    timeout=timeout,
                    deadline=deadline,
                    body_budget=body,
                )
            result = boundary_fetch(
                self.boundary,
                "source",
                url,
                method=method,
                # The boundary sets Host from the declared endpoint itself.
                headers={k: v for k, v in (headers or {}).items() if k.lower() != "host"},
                timeout=timeout,
                deadline=deadline,
                body_budget=body,
                **boundary_profiles(self.boundary),
            )
        except BoundaryDeadlineError:
            raise _too_slow() from None
        except OutboundGuardError as exc:
            if exc.deadline_expired:
                raise _too_slow() from None
            raise
        except BoundaryTransportError:
            raise OutboundGuardError("in-boundary source request failed") from None
        return GuardedResponse(
            status=result.status, headers=dict(result.headers), body=result.body, final_url=url
        )

    def open(self, url: str, headers: dict[str, str]) -> _Stream:
        deadline, left = self._deadline()
        body = BodyBudget(
            total_s=left, min_rate_bps=SOURCE_MIN_RATE_BPS, window_s=SOURCE_RATE_WINDOW_S
        )
        try:
            if self.boundary is None:
                return _GuardedStream(
                    guarded_stream_fetch(
                        url,
                        self.policy,
                        method="GET",
                        headers=headers,
                        timeout=_TIMEOUT_SECONDS,
                        deadline=deadline,
                        body_budget=body,
                    )
                )
            stream = open_boundary_stream(
                self.boundary,
                "source",
                url,
                headers=headers,
                timeout=_TIMEOUT_SECONDS,
                deadline=deadline,
                body_budget=body,
                **boundary_profiles(self.boundary),
            )
        except BoundaryDeadlineError:
            raise _too_slow() from None
        except OutboundGuardError as exc:
            if exc.deadline_expired:
                raise _too_slow() from None
            raise
        return _GuardedStream(_BoundaryAdapter(stream))


class _BoundaryAdapter:
    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self.status = stream.status
        self.headers = stream.headers

    def read(self, size: int) -> bytes:
        return bytes(self._stream.read(size))

    def close(self) -> None:
        self._stream.close()


def _refusal(exc: BaseException) -> SourceIngestionError:
    """The verdict for a request that never got an answer."""
    if isinstance(
        exc,
        DestinationOutsideBoundaryError
        | ResolvedOutsideBoundaryError
        | RouteBlockedByProfileError
        | RouteNotAuthorizedError,
    ):
        # An undeclared source is an external route: the boundary's profile refuses it.
        return SourceIngestionError("source_outside_boundary")
    if isinstance(exc, BoundaryDeadlineError) or (
        isinstance(exc, OutboundGuardError) and exc.deadline_expired
    ):
        return _too_slow()
    if isinstance(exc, OutboundGuardError | BoundaryTransportError | OSError | HTTPException):
        return SourceIngestionError("source_unavailable", transient=True)
    return SourceIngestionError("source_refused_by_policy")


@dataclass(frozen=True)
class S3ObjectPin:
    key: str
    version_id: str
    size_bytes: int
    etag: str


@dataclass(frozen=True)
class S3Snapshot:
    objects: tuple[S3ObjectPin, ...]
    content_type: str
    total_bytes: int
    manifest_sha256: str
    captured_at: str

    def to_json(self) -> dict[str, object]:
        return {
            "objects": [[o.key, o.version_id, o.size_bytes, o.etag] for o in self.objects],
            "content_type": self.content_type,
        }


def _manifest_sha256(objects: tuple[S3ObjectPin, ...], content_type: str) -> str:
    document = {
        "objects": [[o.key, o.version_id, o.size_bytes, o.etag] for o in objects],
        "content_type": content_type,
    }
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _content_type(objects: tuple[S3ObjectPin, ...]) -> str:
    """Declared from the key's suffix and verified from content when the extract is finalized
    (Section 8.1 step 3). Several objects form one extract only as JSONL shards."""
    types = set()
    for pin in objects:
        name = pin.key.rsplit("/", 1)[-1].lower()
        suffix = name[name.rfind(".") :] if "." in name else ""
        types.add(_TYPE_BY_SUFFIX.get(suffix))
    if None in types:
        raise SourceIngestionError("unsupported_object_type")
    if len(objects) > 1 and types != {_JSONL}:
        raise SourceIngestionError("unsupported_multi_object_format")
    return str(types.pop())


def snapshot_s3_source(grant: S3SourceGrant, transport: SourceTransport) -> S3Snapshot:
    """Lists the grant's prefix once and pins the latest live version of every key."""
    config = S3MinioSourceConfig(
        endpoint=grant.endpoint,
        credentials=grant.credentials,
        bucket=grant.bucket,
        tenant_key_prefix=grant.prefix,
        max_preview_records=MAX_SNAPSHOT_VERSIONS,
        page_size=_PAGE_SIZE,
        max_page_fetches=MAX_SNAPSHOT_VERSIONS // _PAGE_SIZE + 1,
    )
    try:
        listing = validate_and_preview_s3_minio_source(
            config, policy=transport.policy, fetch=transport.fetch
        )
    except CrossTenantPrefixError:
        raise SourceIngestionError("cross_tenant_prefix") from None
    except (SourceChangedDuringListingError, DuplicateObjectVersionError):
        raise SourceIngestionError("snapshot_unstable") from None
    except VersioningDisabledError:
        raise SourceIngestionError("versioning_disabled") from None
    except SourceUnavailableError:
        raise SourceIngestionError("source_unavailable", transient=True) from None
    except OverlyBroadGrantError:
        raise SourceIngestionError("source_config_invalid") from None
    except S3MinioSourceValidationError:
        raise SourceIngestionError("source_config_invalid") from None
    except (OutboundPolicyError, PrivacyBoundaryError, SecurityProfileEnforcementError) as exc:
        raise _refusal(exc) from None
    if listing.truncated:
        raise SourceIngestionError("source_too_large")
    objects = tuple(
        sorted(
            (
                S3ObjectPin(o.key, o.version_id, o.size_bytes, o.etag_raw)
                for o in listing.objects
                if o.is_latest and not o.is_delete_marker
            ),
            key=lambda pin: pin.key,
        )
    )
    if not objects:
        raise SourceIngestionError("source_empty")
    if any(not pin.etag for pin in objects):
        raise SourceIngestionError("source_unexpected_response")
    total = sum(pin.size_bytes for pin in objects)
    # At most one separator between two shards.
    if total + len(objects) - 1 > MAX_EXTRACT_BYTES:
        raise SourceIngestionError("source_too_large")
    content_type = _content_type(objects)
    return S3Snapshot(
        objects=objects,
        content_type=content_type,
        total_bytes=total,
        manifest_sha256=_manifest_sha256(objects, content_type),
        captured_at=listing.captured_at,
    )


def snapshot_from_json(document: object, manifest_sha256: str, captured_at: str) -> S3Snapshot:
    """The stored snapshot, re-checked against its own digest before any byte is read again."""
    if not isinstance(document, dict) or set(document) != {"objects", "content_type"}:
        raise SourceIngestionError("snapshot_invalid")
    raw = document["objects"]
    content_type = document["content_type"]
    if not isinstance(raw, list) or not raw or not isinstance(content_type, str):
        raise SourceIngestionError("snapshot_invalid")
    objects: list[S3ObjectPin] = []
    for item in raw:
        if (
            not isinstance(item, list)
            or len(item) != 4
            or not all(isinstance(item[i], str) and item[i] for i in (0, 1, 3))
            or type(item[2]) is not int
            or item[2] < 0
        ):
            raise SourceIngestionError("snapshot_invalid")
        objects.append(S3ObjectPin(item[0], item[1], item[2], item[3]))
    pinned = tuple(objects)
    if _manifest_sha256(pinned, content_type) != manifest_sha256:
        raise SourceIngestionError("snapshot_invalid")
    return S3Snapshot(
        objects=pinned,
        content_type=content_type,
        total_bytes=sum(pin.size_bytes for pin in pinned),
        manifest_sha256=manifest_sha256,
        captured_at=captured_at,
    )


def _window(grant: S3SourceGrant, pin: S3ObjectPin, first: int, last: int) -> tuple[str, dict]:
    signed = sign_request(
        method="GET",
        endpoint=grant.endpoint,
        credentials=grant.credentials,
        canonical_uri=f"/{grant.bucket}/{pin.key}",
        query={"versionId": pin.version_id},
        headers={"range": f"bytes={first}-{last}"},
    )
    # The signature covers the encoded path; send exactly that path on the wire.
    query = signed.url.split("?", 1)[1]
    url = f"{grant.endpoint.base_url}{_uri_encode_path(f'/{grant.bucket}/{pin.key}')}?{query}"
    headers = dict(signed.headers)
    del headers["host"]
    return url, headers


def _status_verdict(status: int) -> SourceIngestionError:
    if status in (404, 409, 412, 416):
        return SourceIngestionError("source_changed")
    if status in (401, 403):
        return SourceIngestionError("source_access_denied")
    if status == 429 or status >= 500:
        return SourceIngestionError("source_unavailable", transient=True)
    return SourceIngestionError("source_unexpected_response")


def _read_window(
    grant: S3SourceGrant, pin: S3ObjectPin, first: int, last: int, transport: SourceTransport
) -> Iterator[bytes]:
    """Bytes `first..last` of exactly this version, or a verdict -- never fewer bytes."""
    url, headers = _window(grant, pin, first, last)
    try:
        stream = transport.open(url, headers)
    except (
        OutboundPolicyError,
        OutboundGuardError,
        PrivacyBoundaryError,
        SecurityProfileEnforcementError,
        OSError,
    ) as exc:
        raise _refusal(exc) from None
    try:
        if stream.status != 206:
            raise _status_verdict(stream.status)
        span = _CONTENT_RANGE.fullmatch((stream.header("content-range") or "").strip())
        etag = (stream.header("etag") or "").strip().strip('"')
        version = stream.header("x-amz-version-id")
        if (
            span is None
            or (int(span[1]), int(span[2]), int(span[3])) != (first, last, pin.size_bytes)
            or etag != pin.etag
            or (version is not None and version != pin.version_id)
        ):
            raise SourceIngestionError("source_changed")
        remaining = last - first + 1
        while remaining:
            try:
                data = stream.read(min(_READ_BYTES, remaining))
            except (OSError, HTTPException, BoundaryTransportError):
                data = b""
            if not data:
                raise SourceIngestionError("source_truncated", transient=True)
            remaining -= len(data)
            yield data
    finally:
        stream.close()


def _ends_with_newline(grant: S3SourceGrant, pin: S3ObjectPin, transport: SourceTransport) -> bool:
    last = pin.size_bytes - 1
    return b"".join(_read_window(grant, pin, last, last, transport)) == b"\n"


def s3_extract_chunks(
    grant: S3SourceGrant,
    snapshot: S3Snapshot,
    transport: SourceTransport,
    position: object,
) -> Iterator[ExtractChunk]:
    """The extract from `position` (`[object index, offset]`, `offset == size` meaning the
    separator after that object) to its end."""
    if (
        not isinstance(position, list)
        or len(position) != 2
        or not all(type(value) is int for value in position)
        or not 0 <= position[0] < len(snapshot.objects)
        or not 0 <= position[1] <= snapshot.objects[position[0]].size_bytes
    ):
        raise SourceIngestionError("watermark_invalid")
    index, offset = position
    last_object = len(snapshot.objects) - 1
    while index <= last_object:
        pin = snapshot.objects[index]
        tail = b""
        while offset < pin.size_bytes:
            end = min(offset + WINDOW_BYTES, pin.size_bytes) - 1
            for data in _read_window(grant, pin, offset, end, transport):
                yield ExtractChunk(data, [index, offset])
                offset += len(data)
                tail = data[-1:]
        if index < last_object and pin.size_bytes:
            ended = tail == b"\n" if tail else _ends_with_newline(grant, pin, transport)
            if not ended:
                yield ExtractChunk(b"\n", [index, pin.size_bytes])
        index, offset = index + 1, 0
