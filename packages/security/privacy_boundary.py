"""FTF-H027 -- the declared private data boundary, enforced at each effect (§11-12, §65, §77, §81).

FTF-0901 `enforce_effect` decides whether a destination *kind* is allowed under
the profile in force, but it trusts its caller to say which kind a destination
is. FTF-H006 `guarded_fetch` validates a resolved address against an allowlist,
but lets any public address through. Neither one knows where the
organization's boundary is. This module is that missing piece: a closed,
validated manifest (`infra/policies/private_data_plane.yaml`) records the
boundary (account, cluster, network, storage, region, operator identities)
and, for every sensitive surface, the exact internal endpoints that surface
may reach. A destination's kind is derived from that manifest. It is never
taken from the caller.

* `parse_private_boundary` / `load_private_boundary` refuse anything outside
  the closed shape: an unknown or missing key or surface, a wrong type, a
  public, default-route, link-local, IPv4-mapped or cloud-metadata network, a
  host outside its own network, a port outside 1..65535, or the same endpoint
  name declared with two different meanings. A surface with no endpoint is
  allowed and means "nothing on this surface may leave the process".
* `classify_destination` maps (surface, URL) to a 0901 `Destination`. A URL is
  internal only when its exact (scheme, host, port) is declared on that same
  surface. A host spelled another way, an endpoint declared on a different
  surface, or any undeclared host is external. Classification never resolves
  DNS.
* `boundary_fetch` is the only effect path. It classifies, then runs
  `enforce_effect` with the boundary's own profile as a floor, so a weaker
  organization, project or job setting cannot lower it. An external
  destination is refused by 0901 (`zero_egress`/`air_gapped`, or `standard`
  with no authorization). If 0901 would allow it, this module still refuses
  with `destination_outside_boundary`: an authorized external route belongs
  to its own provider adapter (FTF-0617/0907), never to the boundary fetcher.
  An internal destination is resolved once. Every address must pass H006
  `validate_resolved_address` AND fall inside the endpoint's own declared
  network, which closes DNS rebinding to a public address (H006 alone admits
  public addresses). The connection is then pinned to that exact address
  through H006's own pinned transport. Redirects are never followed.
* The `telemetry` surface accepts no raw body. `send_boundary_telemetry`
  builds the event with FTF-0903 `emit_event` first, so content is refused
  before any socket opens. A worker cannot post an arbitrary payload to the
  permitted collector through this module (§12). `send_boundary_spans`
  (FTF-0006-F1) is the OTLP/HTTP trace export on the same surface: its body is
  written by `otlp_spans.encode_spans` from spans each checked as an FTF-0903
  `span` event, never from a caller's bytes.

Errors carry a stable `code`, and their messages are constant: they never
echo a host, URL, path or body (§65.4).

Scope (disclosed): this is process-scope enforcement. A malicious worker that
opens its own raw socket bypasses any in-process control. Cluster-scope CNI
enforcement of the same boundary (DNS resolver, IPv6, metadata, pod RBAC) is
FTF-H027-P3, and real Temporal history inspection is FTF-H027-P2. A passing
run means the tested controls passed in that environment. It never means
"no leakage is possible": operator access, model memorization and a
privileged-host compromise stay outside it, and the manifest's
`threat_model_exclusions` must name them.

UNWIRED: no product service calls `boundary_fetch` yet. The surfaces it
polices are separate, dependency-gated tasks (the FTF-0901/0903/0906
blank-`proving_symbol` precedent).
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from http.client import (
    HTTPConnection,
    HTTPException,
    HTTPMessage,
    HTTPResponse,
    HTTPSConnection,
    IncompleteRead,
)
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from urllib.parse import urlsplit

from app.services.project_security_profile import (
    SECURITY_PROFILE_LEVELS,
    resolve_effective_security_profile,
)
from packages.security.content_free_telemetry import ContentRef, TelemetryEvent, emit_event
from packages.security.otlp_spans import ExportSpan, encode_spans
from packages.security.outbound_guard import (
    FETCH_BODY,
    HEADER_DEADLINE_S,
    STREAM_BODY,
    BodyBudget,
    BodyMeter,
    BodyTooSlowError,
    GuardedResponse,
    OutboundGuardError,
    StreamCutError,
    _abort_connection,
    _build_connection,
    _keep_socket,
    check_max_bytes,
    guarded_fetch,
    guarded_stream_fetch,
    read_capped,
    resolve_and_validate,
)
from packages.security.security_profile_enforcement import (
    Destination,
    EffectDecision,
    EffectRequest,
    RouteAuthorization,
    SecurityProfileEnforcementError,
    enforce_effect,
)
from packages.security.url_policy import (
    _CLOUD_METADATA_HOSTNAMES,
    _CLOUD_METADATA_NETWORKS,
    ConnectionPolicy,
    OutboundPolicyError,
    normalize_host_literal,
    validate_resolved_address,
    validate_url_shape,
)

__all__ = [
    "BOUNDARY_SURFACES",
    "SURFACE_TO_EFFECT_SURFACE",
    "ENDPOINT_SCHEMES",
    "FETCH_SCHEMES",
    "THREAT_MODEL_EXCLUSIONS",
    "REQUIRED_THREAT_MODEL_EXCLUSIONS",
    "PrivacyBoundaryError",
    "InvalidBoundaryManifestError",
    "InvalidBoundaryRequestError",
    "DestinationOutsideBoundaryError",
    "ResolvedOutsideBoundaryError",
    "RawTelemetryRefusedError",
    "BoundaryTransportError",
    "BoundaryEndpoint",
    "BoundaryDeployment",
    "PrivateBoundary",
    "BoundaryClassification",
    "BoundaryFetchResult",
    "parse_private_boundary",
    "load_private_boundary",
    "boundary_digest",
    "admit_tcp_destination",
    "connect_in_boundary",
    "classify_destination",
    "endpoint_connection_policy",
    "boundary_fetch",
    "send_boundary_telemetry",
    "send_boundary_spans",
    "BOUNDARY_ENV_VAR",
    "BOUNDARY_REFUSALS",
    "refusal_events",
    "BoundaryStream",
    "open_boundary_stream",
    "boundary_profiles",
    "runtime_private_boundary",
    "BoundaryURLResponse",
    "urlopen_in_boundary",
    "guarded_fetch_in_boundary",
    "guarded_stream_fetch_in_boundary",
    "BoundaryGuardedStream",
]

# The goal's surfaces (source, previews, data, embeddings, training, judge,
# registry, history, browser) plus the telemetry collector.
BOUNDARY_SURFACES: tuple[str, ...] = (
    "source",
    "preview",
    "data",
    "embedding",
    "training",
    "judge",
    "registry",
    "history",
    "browser",
    "telemetry",
    "identity",
    "gateway",
    "secrets",
    "review",
)
# Each boundary surface is policed under the FTF-0901 surface it belongs to.
SURFACE_TO_EFFECT_SURFACE: Mapping[str, str] = MappingProxyType(
    {
        "source": "source",
        "preview": "data",
        "data": "data",
        "embedding": "model",
        "training": "model",
        "judge": "judge",
        "registry": "storage",
        "history": "history",
        "browser": "browser",
        "telemetry": "history",
        # The organization's identity provider (OIDC discovery, JWKS, token): an
        # outside system the organization owns that the Factory reads from, so FTF-0901
        # `source` (Control-plane ruling, FTF-H027-P4b). Evidence labels it `identity`,
        # never as a dataset source.
        "identity": "source",
        # The LiteLLM gateway (catalog discovery, connection validation, model info,
        # capability probes, route attestation): model traffic, so FTF-0901 `model`
        # (Control-plane ruling, FTF-H027-P4c). Evidence labels it `gateway`, apart from
        # the `judge` surface the LLM judge uses.
        "gateway": "model",
        # The secret backend (OpenBao): credentials the Factory reads, held in storage the
        # organization runs -- FTF-0901 `storage` (Control-plane ruling, FTF-H027-P4c-B).
        "secrets": "storage",
        # The review tool (Argilla): identities, workspaces and the dataset records people
        # review -- FTF-0901 `data` (Control-plane ruling, FTF-H027-P4c-B).
        "review": "data",
    }
)
ENDPOINT_SCHEMES: tuple[str, ...] = ("http", "https", "tcp")
FETCH_SCHEMES: tuple[str, ...] = ("http", "https")
THREAT_MODEL_EXCLUSIONS: tuple[str, ...] = (
    "authorized_operator_access",
    "model_memorization",
    "privileged_host_compromise",
    "ciphertext_only_capture",
)
# §11.1 / negative acceptance: the remaining operator and memorization risks are
# always reported, never silently dropped from a boundary declaration.
REQUIRED_THREAT_MODEL_EXCLUSIONS: frozenset[str] = frozenset(THREAT_MODEL_EXCLUSIONS)

# The only networks an endpoint may live in. Explicit and auditable: RFC 1918,
# IPv4 loopback, IPv6 loopback and IPv6 unique-local. Link-local (and with it
# 169.254.169.254), CGNAT (100.100.100.200), IPv4-mapped and NAT64 ranges are
# outside every one of them.
_PERMITTED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)

_SCHEMA_VERSION = 1
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.:/@-]{0,127}")
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DNS_NAME_RE = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL}){{0,9}}")
_MAX_ENDPOINTS_PER_SURFACE = 32
_MAX_OPERATORS = 32
_MAX_BODY_BYTES = 1_048_576
_MAX_RESPONSE_BYTES = 1_048_576
_MAX_HEADERS = 32
_MAX_TIMEOUT_SECONDS = 60.0
_FETCH_METHODS = ("GET", "POST", "PUT")
_STREAM_METHODS = ("GET", "HEAD", "POST", "PUT", "DELETE")
BOUNDARY_ENV_VAR = "SOVRA_PRIVATE_BOUNDARY"
# Only the telemetry surface refuses a raw body (FTF-0903 events only).
_ACCEPTS_RAW_BODY: Mapping[str, bool] = MappingProxyType(
    {surface: surface != "telemetry" for surface in BOUNDARY_SURFACES}
)
# Request target: printable ASCII only (no space, control or non-ASCII byte), so
# http.client never raises an exception that echoes the path.
_REQUEST_TARGET_RE = re.compile(r"/[\x21-\x7e]*")

_TOP_KEYS = frozenset(
    {
        "schema_version",
        "boundary_id",
        "profile",
        "deployment",
        "threat_model_exclusions",
        "surfaces",
    }
)
_DEPLOYMENT_TEXT_KEYS = ("account", "cluster", "network", "storage", "region")
_DEPLOYMENT_KEYS = frozenset((*_DEPLOYMENT_TEXT_KEYS, "operator_identities"))
_ENDPOINT_KEYS = frozenset({"name", "scheme", "host", "port", "network"})


class PrivacyBoundaryError(Exception):
    """Base. Every subclass carries a stable `code`, and messages never echo input."""

    code = "privacy_boundary_error"


class InvalidBoundaryManifestError(PrivacyBoundaryError):
    code = "boundary_manifest_invalid"


class InvalidBoundaryRequestError(PrivacyBoundaryError):
    code = "boundary_request_invalid"


class DestinationOutsideBoundaryError(PrivacyBoundaryError):
    """The destination is not a declared endpoint of this surface. The boundary
    fetcher never performs it, even where a profile would allow it."""

    code = "destination_outside_boundary"


class ResolvedOutsideBoundaryError(PrivacyBoundaryError):
    """A declared endpoint resolved to an address outside its own declared
    network (DNS rebinding), or to an address H006 refuses."""

    code = "resolved_outside_boundary"


class RawTelemetryRefusedError(PrivacyBoundaryError):
    """The telemetry surface takes only FTF-0903 events, never a raw body."""

    code = "raw_telemetry_refused"


class BoundaryTransportError(PrivacyBoundaryError):
    """An authorized, in-boundary connection failed (refused, reset, TLS,
    timeout, oversized response). Stays a failure (Law 17)."""

    code = "boundary_transport_failed"


class BoundaryDeadlineError(BoundaryTransportError):
    """An in-boundary exchange that ran past its time budget (FTF-H012-P3-F1): the header
    phase past its `deadline`, or the body past its `BodyBudget`. The H006-shaped entry
    points raise it as an `OutboundGuardError` with `deadline_expired` set (a body as
    `BodyTooSlowError`)."""

    code = "boundary_deadline_exceeded"


# Every exception by which the boundary refuses a call before it opens a connection:
# its own errors and an FTF-0901 profile refusal. Callers outside this package look it
# up instead of importing both classes (FTF-H027-P4b).
BOUNDARY_REFUSALS: tuple[type[Exception], ...] = (
    PrivacyBoundaryError,
    SecurityProfileEnforcementError,
)

# FTF-H027-P4c (Control-plane ruling): every refusal at a boundary entry point is also the
# boundary's own content-free event (FTF-0903 `log`, `boundary_refused_<surface>`), kept in
# a bounded process log for the per-deployment FTF-0909 evidence and logged. Surface and
# refusal code only: never a URL, host, header or body.
_REFUSAL_LOG_MAX = 1024
_REFUSALS: deque[tuple[str, str]] = deque(maxlen=_REFUSAL_LOG_MAX)
_REFUSAL_LOGGER = logging.getLogger("sovra.boundary")


def refusal_events() -> tuple[tuple[str, str], ...]:
    """The boundary refusals this process recorded, oldest first, as (surface, code)."""
    return tuple(_REFUSALS)


def _record_refusal(surface: object, exc: BaseException) -> None:
    if isinstance(exc, BoundaryTransportError):
        # A failed in-boundary connection is an outage, not a refusal (Law 17).
        return
    name = surface if type(surface) is str and surface in BOUNDARY_SURFACES else "unknown"
    code = getattr(exc, "code", "profile_refused")
    if type(code) is not str or not code:
        code = "profile_refused"
    event = emit_event("log", {"level": "warning", "message_code": f"boundary_refused_{name}"})
    _REFUSALS.append((name, code))
    _REFUSAL_LOGGER.warning("%s: %s", event.fields["message_code"], code)


def _record_manifest_invalid(exc: InvalidBoundaryManifestError) -> None:
    """The boundary's own event for a manifest that does not load: an FTF-0903 `log` event
    `boundary_manifest_invalid` in the same bounded process log as the refusals. No surface is
    known where the manifest is loaded, so it is recorded as `unknown`."""
    event = emit_event("log", {"level": "error", "message_code": exc.code})
    _REFUSALS.append(("unknown", exc.code))
    _REFUSAL_LOGGER.error("%s", event.fields["message_code"])


Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class BoundaryEndpoint:
    name: str
    scheme: str
    host: str
    port: int
    network: Network


@dataclass(frozen=True)
class BoundaryDeployment:
    account: str
    cluster: str
    network: str
    storage: str
    region: str
    operator_identities: tuple[str, ...]


@dataclass(frozen=True)
class PrivateBoundary:
    boundary_id: str
    profile: str
    deployment: BoundaryDeployment
    threat_model_exclusions: tuple[str, ...]
    surfaces: Mapping[str, tuple[BoundaryEndpoint, ...]]
    digest: str


@dataclass(frozen=True)
class BoundaryClassification:
    surface: str
    destination: Destination
    endpoint: BoundaryEndpoint | None


@dataclass(frozen=True)
class BoundaryFetchResult:
    surface: str
    endpoint_name: str
    status: int
    headers: Mapping[str, str]
    body: bytes
    decision: EffectDecision


# -- manifest validation ---------------------------------------------------


def _manifest_error(message: str) -> InvalidBoundaryManifestError:
    return InvalidBoundaryManifestError(message)


def _exact_mapping(value: object, keys: frozenset[str], what: str) -> Mapping[str, object]:
    if type(value) is not dict:
        raise _manifest_error(f"{what} must be a mapping")
    if set(value) != keys:
        raise _manifest_error(f"{what} must have exactly its declared keys")
    return value


def _pattern(value: object, pattern: re.Pattern[str], what: str) -> str:
    if type(value) is not str or not pattern.fullmatch(value):
        raise _manifest_error(f"{what} is malformed")
    return value


def _list(value: object, what: str, *, maximum: int, allow_empty: bool) -> list[object]:
    if type(value) is not list:
        raise _manifest_error(f"{what} must be a list")
    if not allow_empty and not value:
        raise _manifest_error(f"{what} must not be empty")
    if len(value) > maximum:
        raise _manifest_error(f"{what} is too long")
    return value


_UNSPECIFIED_NETWORKS: dict[int, tuple[Network, ...]] = {
    4: (ipaddress.ip_network("0.0.0.0/32"),),
    6: (ipaddress.ip_network("::/128"),),
}


def _permitted_network(value: object, what: str) -> Network:
    if type(value) is not str:
        raise _manifest_error(f"{what} must be a CIDR string")
    try:
        network = ipaddress.ip_network(value, strict=True)
    except ValueError as exc:
        raise _manifest_error(f"{what} is not a canonical CIDR") from exc
    # FTF-H027-J2: the unspecified address (0.0.0.0, ::) is a wildcard, never a destination.
    if any(network.overlaps(unspecified) for unspecified in _UNSPECIFIED_NETWORKS[network.version]):
        raise _manifest_error(f"{what} contains an unspecified address")
    if not any(
        network.version == allowed.version and network.subnet_of(allowed)  # type: ignore[arg-type]
        for allowed in _PERMITTED_NETWORKS
    ):
        raise _manifest_error(f"{what} is outside every permitted private network")
    if any(
        network.version == metadata.version and network.overlaps(metadata)
        for metadata in _CLOUD_METADATA_NETWORKS
    ):
        raise _manifest_error(f"{what} contains a cloud-metadata address")
    return network


def _endpoint_host(value: object, network: Network, what: str) -> str:
    if type(value) is not str:
        raise _manifest_error(f"{what} must be a string")
    try:
        literal = ipaddress.ip_address(value)
    except ValueError:
        literal = None
    if literal is not None:
        if str(literal) != value:
            raise _manifest_error(f"{what} must be a canonical IP literal")
        if literal not in network:
            raise _manifest_error(f"{what} is outside its own declared network")
        return value
    if normalize_host_literal(value) is not None:
        raise _manifest_error(f"{what} is an alternate IP encoding")
    if not _DNS_NAME_RE.fullmatch(value):
        raise _manifest_error(f"{what} is not a lowercase DNS name")
    if value in _CLOUD_METADATA_HOSTNAMES:
        raise _manifest_error(f"{what} names a cloud-metadata service")
    return value


def _specified_host(value: object, what: str) -> None:
    """FTF-H027-J2: a host that is the unspecified address (0.0.0.0, ::) is a wildcard, never a
    destination; refused before its network is consulted."""
    try:
        literal = ipaddress.ip_address(value) if type(value) is str else None
    except ValueError:
        return
    if literal is not None and literal.is_unspecified:
        raise _manifest_error(f"{what} is an unspecified address")


def _endpoint(value: object, what: str) -> BoundaryEndpoint:
    raw = _exact_mapping(value, _ENDPOINT_KEYS, what)
    name = _pattern(raw["name"], _ID_RE, f"{what} name")
    scheme = raw["scheme"]
    if type(scheme) is not str or scheme not in ENDPOINT_SCHEMES:
        raise _manifest_error(f"{what} scheme is not permitted")
    port = raw["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise _manifest_error(f"{what} port is out of range")
    network = _permitted_network(raw["network"], f"{what} network")
    _specified_host(raw["host"], f"{what} host")
    host = _endpoint_host(raw["host"], network, f"{what} host")
    return BoundaryEndpoint(name, scheme, host, port, network)


def _canonical(
    boundary_id: str,
    profile: str,
    deployment: BoundaryDeployment,
    exclusions: tuple[str, ...],
    surfaces: Mapping[str, tuple[BoundaryEndpoint, ...]],
) -> bytes:
    document = {
        "schema_version": _SCHEMA_VERSION,
        "boundary_id": boundary_id,
        "profile": profile,
        "deployment": {
            **{key: getattr(deployment, key) for key in _DEPLOYMENT_TEXT_KEYS},
            "operator_identities": list(deployment.operator_identities),
        },
        "threat_model_exclusions": list(exclusions),
        "surfaces": {
            surface: [
                {
                    "name": e.name,
                    "scheme": e.scheme,
                    "host": e.host,
                    "port": e.port,
                    "network": str(e.network),
                }
                for e in surfaces[surface]
            ]
            for surface in BOUNDARY_SURFACES
        },
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


def parse_private_boundary(document: object) -> PrivateBoundary:
    """Validate one boundary document (the parsed YAML mapping). Fail closed."""
    raw = _exact_mapping(document, _TOP_KEYS, "boundary manifest")
    version = raw["schema_version"]
    if type(version) is not int or version != _SCHEMA_VERSION:
        raise _manifest_error("boundary manifest schema_version is not supported")
    boundary_id = _pattern(raw["boundary_id"], _ID_RE, "boundary_id")
    profile = raw["profile"]
    if type(profile) is not str or profile not in SECURITY_PROFILE_LEVELS:
        raise _manifest_error("boundary profile is not a known security profile")

    dep = _exact_mapping(raw["deployment"], _DEPLOYMENT_KEYS, "deployment")
    texts = {
        key: _pattern(dep[key], _TEXT_RE, f"deployment {key}") for key in _DEPLOYMENT_TEXT_KEYS
    }
    operators = _list(
        dep["operator_identities"], "operator_identities", maximum=_MAX_OPERATORS, allow_empty=False
    )
    operator_ids = tuple(_pattern(op, _ID_RE, "operator identity") for op in operators)
    if len(set(operator_ids)) != len(operator_ids):
        raise _manifest_error("operator_identities has a duplicate")
    deployment = BoundaryDeployment(operator_identities=tuple(sorted(operator_ids)), **texts)

    exclusions_raw = _list(
        raw["threat_model_exclusions"],
        "threat_model_exclusions",
        maximum=len(THREAT_MODEL_EXCLUSIONS),
        allow_empty=False,
    )
    # At most four entries that must equal the four required risks: an unknown,
    # duplicated or missing entry all fail this one comparison.
    if any(type(item) is not str for item in exclusions_raw):
        raise _manifest_error("threat_model_exclusions has a non-string entry")
    exclusions = cast(list[str], exclusions_raw)
    if set(exclusions) != REQUIRED_THREAT_MODEL_EXCLUSIONS:
        raise _manifest_error("threat_model_exclusions must name every remaining risk")

    surfaces_raw = _exact_mapping(raw["surfaces"], frozenset(BOUNDARY_SURFACES), "surfaces")
    surfaces: dict[str, tuple[BoundaryEndpoint, ...]] = {}
    by_name: dict[str, BoundaryEndpoint] = {}
    for surface in BOUNDARY_SURFACES:
        items = _list(
            surfaces_raw[surface],
            f"surface {surface}",
            maximum=_MAX_ENDPOINTS_PER_SURFACE,
            allow_empty=True,
        )
        endpoints: list[BoundaryEndpoint] = []
        for index, item in enumerate(items):
            endpoint = _endpoint(item, f"surface {surface} endpoint {index}")
            if any(
                (e.scheme, e.host, e.port) == (endpoint.scheme, endpoint.host, endpoint.port)
                for e in endpoints
            ):
                raise _manifest_error(f"surface {surface} declares one destination twice")
            known = by_name.setdefault(endpoint.name, endpoint)
            if known != endpoint:
                raise _manifest_error("one endpoint name is declared with two meanings")
            endpoints.append(endpoint)
        surfaces[surface] = tuple(sorted(endpoints, key=lambda e: e.name))

    # The telemetry collector accepts only FTF-0903 events. If its destination were
    # also declared on another surface, a raw POST through that surface would reach
    # the same collector (FTF-H027-P1 L2 round 1), so it is exclusive to telemetry.
    # Compared by port and address range, never by spelling: a DNS name, an IP
    # literal and an alias in a wider network can all reach the same collector.
    other_surfaces = dict(surfaces)
    del other_surfaces["telemetry"]
    others = [e for endpoints_on_surface in other_surfaces.values() for e in endpoints_on_surface]
    for collector in surfaces["telemetry"]:
        if any(
            e.port == collector.port
            and e.network.version == collector.network.version
            and e.network.overlaps(collector.network)
            for e in others
        ):
            raise _manifest_error("a telemetry collector is also declared on another surface")

    ordered_exclusions = tuple(sorted(exclusions))
    frozen_surfaces = MappingProxyType(surfaces)
    digest = hashlib.sha256(
        _canonical(boundary_id, profile, deployment, ordered_exclusions, frozen_surfaces)
    ).hexdigest()
    return PrivateBoundary(
        boundary_id, profile, deployment, ordered_exclusions, frozen_surfaces, digest
    )


def _unique_key_loader() -> type:
    """A `yaml.SafeLoader` subclass that refuses a repeated mapping key. Plain
    `safe_load` silently keeps the last one, so a second `profile:` or `judge:` line
    could lower the floor or add an endpoint that a reader of the file never sees.
    Built on first use: PyYAML is imported only when a manifest is actually loaded,
    so callers that never load one (a process with SOVRA_PRIVATE_BOUNDARY unset)
    do not need it."""
    import yaml

    class _UniqueKeySafeLoader(yaml.SafeLoader):
        def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
            # Merge keys (`<<`) are expanded first, so a key a merge repeats is caught.
            self.flatten_mapping(node)
            keys = [self.construct_object(key_node) for key_node, _ in node.value]
            try:
                unique = set(keys)
            except TypeError as exc:  # an unhashable key (a YAML list or mapping)
                raise _manifest_error("boundary manifest has an unhashable key") from exc
            if len(unique) != len(keys):
                raise _manifest_error("boundary manifest repeats a key")
            return super().construct_mapping(node, True)  # deep: nested values built now

    return _UniqueKeySafeLoader


def load_private_boundary(path: str | Path) -> PrivateBoundary:
    """Read and validate a boundary file with a SafeLoader that refuses repeated keys."""
    import yaml

    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _manifest_error("boundary manifest cannot be read") from exc
    try:
        document = yaml.load(text, Loader=_unique_key_loader())  # noqa: S506 -- SafeLoader subclass
    except (yaml.YAMLError, RecursionError) as exc:
        raise _manifest_error("boundary manifest is not valid YAML") from exc
    return parse_private_boundary(document)


def boundary_digest(boundary: PrivateBoundary) -> str:
    """The sha256 of the canonical boundary, recomputed (never the stored field)."""
    if type(boundary) is not PrivateBoundary:
        raise InvalidBoundaryRequestError("boundary must be a PrivateBoundary")
    return hashlib.sha256(
        _canonical(
            boundary.boundary_id,
            boundary.profile,
            boundary.deployment,
            boundary.threat_model_exclusions,
            boundary.surfaces,
        )
    ).hexdigest()


# -- classification and effects --------------------------------------------


def _checked_boundary(boundary: object) -> PrivateBoundary:
    checked = cast(PrivateBoundary, boundary)
    # boundary_digest itself refuses anything that is not a PrivateBoundary.
    if boundary_digest(checked) != checked.digest:
        raise InvalidBoundaryRequestError("boundary was altered after validation")
    return checked


def _surface(value: object) -> str:
    if type(value) is not str or value not in BOUNDARY_SURFACES:
        raise InvalidBoundaryRequestError("surface is not a boundary surface")
    return value


def _url_parts(url: object) -> tuple[str, str, int] | None:
    """(scheme, host, port) exactly as written, or None when unparseable."""
    if type(url) is not str or not url or len(url) > 2048:
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    # Userinfo ("u:p@host") never survives the netloc == hostname check below.
    scheme = parsed.scheme
    host = parsed.hostname
    # `hostname` lowercases; compare against what was really written so a
    # mixed-case spelling is a different (undeclared) destination.
    netloc_host = parsed.netloc.rsplit(":", 1)[0].removeprefix("[").removesuffix("]")
    if host is None or port is None or netloc_host != host:
        return None
    return scheme, host, port


def classify_destination(
    boundary: PrivateBoundary, surface: str, url: str
) -> BoundaryClassification:
    """Internal only for an exact declared (scheme, host, port) on this surface."""
    checked = _checked_boundary(boundary)
    name = _surface(surface)
    parts = _url_parts(url)
    if parts is not None:
        for endpoint in checked.surfaces[name]:
            if (endpoint.scheme, endpoint.host, endpoint.port) == parts:
                return BoundaryClassification(name, Destination("internal"), endpoint)
    return BoundaryClassification(name, Destination("external", provider="undeclared"), None)


def endpoint_connection_policy(endpoint: BoundaryEndpoint) -> ConnectionPolicy:
    """The H006 policy for exactly one endpoint: its scheme, port and network."""
    if type(endpoint) is not BoundaryEndpoint or endpoint.scheme not in FETCH_SCHEMES:
        raise InvalidBoundaryRequestError("endpoint is not a fetchable boundary endpoint")
    return ConnectionPolicy(
        name=f"boundary-{endpoint.name}",
        allowed_schemes=frozenset({endpoint.scheme}),
        allowed_ports=frozenset({endpoint.port}),
        explicit_private_allowlist=(endpoint.network,),
    )  # ConnectionPolicy's defaults: no redirects, max_redirects 0


def _pinned_address(
    url: str,
    endpoint: BoundaryEndpoint,
    policy: ConnectionPolicy,
    caller_policy: ConnectionPolicy | None = None,
) -> str:
    try:
        literal = normalize_host_literal(endpoint.host)
        if literal is not None:
            validate_resolved_address(endpoint.host, literal, policy)
            addresses: list[Address] = [literal]
        else:
            addresses = [
                ipaddress.ip_address(ip)
                for _family, ip in resolve_and_validate(endpoint.host, endpoint.port, policy)
            ]
    except OutboundPolicyError:
        raise ResolvedOutsideBoundaryError("declared endpoint failed address validation") from None
    except OutboundGuardError:
        raise BoundaryTransportError("declared endpoint did not resolve") from None
    for address in addresses:
        if address not in endpoint.network:
            raise ResolvedOutsideBoundaryError(
                "declared endpoint resolved outside its declared network"
            )
        if caller_policy is not None:
            # FTF-H027-P4c: the caller's own H006 policy still governs the address the
            # boundary pinned -- the boundary narrows a call, it never widens one.
            try:
                validate_resolved_address(endpoint.host, address, caller_policy)
            except OutboundPolicyError:
                raise ResolvedOutsideBoundaryError(
                    "declared endpoint is outside the caller's own connection policy"
                ) from None
    return str(addresses[0])


def connect_in_boundary(
    boundary: PrivateBoundary,
    surface: str,
    scheme: str,
    host: object,
    port: object,
    timeout: float,
) -> socket.socket:
    """A TCP connection to a declared endpoint, for a reachability probe (FTF-H027-P3b).

    The destination must be declared on `surface` with this exact scheme, host and port, and
    FTF-0901 must allow the effect at the boundary's profile; every address the name resolves
    to must lie in the declared network, and only the one validated address is dialled. A
    refusal is the boundary's coded error, recorded as a refusal event, before any socket.
    Nothing is sent on the connection: the caller only learns that the endpoint accepts it."""
    try:
        if type(host) is not str or not host or type(port) is not int or not 0 < port < 65536:
            raise DestinationOutsideBoundaryError("destination is not a host and port")
        literal = host if ":" not in host else f"[{host}]"
        url = f"{scheme}://{literal}:{port}/"
        _name, endpoint, _decision, _headers_unused = _admit(
            boundary,
            surface,
            url,
            authorization=None,
            headers=None,
            timeout=timeout,
            allow_telemetry=False,
            **boundary_profiles(boundary),
        )
        network_policy = ConnectionPolicy(
            name=f"boundary-{endpoint.name}",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({endpoint.port}),
            explicit_private_allowlist=(endpoint.network,),
        )
        pinned = _pinned_address(url, endpoint, network_policy)
    except BOUNDARY_REFUSALS as exc:
        _record_refusal(surface, exc)
        raise
    return socket.create_connection((pinned, endpoint.port), timeout=timeout)


def admit_tcp_destination(
    boundary: PrivateBoundary, surface: str, host: object, port: object
) -> str:
    """Refuse-before-connect for a client that is not HTTP (a database driver; FTF-H027-P4c-B).

    The destination must be a `tcp` endpoint declared on `surface` by exact host and port,
    and FTF-0901 must allow the effect at the boundary's own profile; the endpoint is then
    resolved, every address must lie in its declared network, and the one validated address
    is returned for the caller to dial directly (so the driver never re-resolves the name).
    A refusal is the boundary's coded error, recorded as a refusal event, before any socket.
    """
    try:
        if type(host) is not str or not host or type(port) is not int or not 0 < port < 65536:
            raise DestinationOutsideBoundaryError("destination is not a host and port")
        literal = host if ":" not in host else f"[{host}]"
        url = f"tcp://{literal}:{port}/"
        _name, endpoint, _decision, _headers_unused = _admit(
            boundary,
            surface,
            url,
            authorization=None,
            headers=None,
            timeout=10.0,
            allow_telemetry=False,
            **boundary_profiles(boundary),
        )
        network_policy = ConnectionPolicy(
            name=f"boundary-{endpoint.name}",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({endpoint.port}),
            explicit_private_allowlist=(endpoint.network,),
        )
        return _pinned_address(url, endpoint, network_policy)
    except BOUNDARY_REFUSALS as exc:
        _record_refusal(surface, exc)
        raise


def _headers(value: object) -> dict[str, str]:
    if value is None:
        return {}
    if type(value) is not dict or len(value) > _MAX_HEADERS:
        raise InvalidBoundaryRequestError("headers must be a small dict of strings")
    for key, item in value.items():
        if type(key) is not str or type(item) is not str:
            raise InvalidBoundaryRequestError("headers must be a small dict of strings")
        if any(c in key + item for c in "\r\n\x00"):
            raise InvalidBoundaryRequestError("headers must not contain line breaks")
        if key.lower() == "host":
            raise InvalidBoundaryRequestError("the Host header is set from the endpoint only")
    return dict(value)


def _open(
    url: str,
    endpoint: BoundaryEndpoint,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
    caller_policy: ConnectionPolicy | None = None,
    deadline: float = HEADER_DEADLINE_S,
) -> tuple[HTTPConnection, HTTPResponse]:
    """Validate the request target, pin the endpoint's validated address, send the
    request and return the open connection and response (body not yet read).

    `deadline` (FTF-H027-P4c-B; seconds from entry; FTF-H012-P3-F1: always finite) is one
    total budget for connect, TLS, status line and headers -- the plain FTF-H006 path's
    watchdog: when it expires the connection is shut down and the call fails with
    `BoundaryDeadlineError`. The body is bounded by the caller's `BodyMeter`."""
    started = time.monotonic()
    parsed = urlsplit(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if not _REQUEST_TARGET_RE.fullmatch(path):
        raise InvalidBoundaryRequestError("request path must be printable ASCII")
    policy = endpoint_connection_policy(endpoint)
    pinned_ip = _pinned_address(url, endpoint, policy, caller_policy)
    request_headers = dict(headers)
    request_headers["Connection"] = "close"
    # A budget already spent before the connection is built needs no separate check: its
    # non-positive socket timeout fails the connect (a transport failure, before any byte is
    # sent) and its watchdog fires at once.
    if not _valid_deadline(deadline):
        raise InvalidBoundaryRequestError("deadline must be a positive finite number")
    remaining: float = deadline - (time.monotonic() - started)
    if remaining <= 0:
        # Spent before any socket: a failed call, with no request sent.
        raise BoundaryTransportError("in-boundary call exceeded its deadline")
    conn: HTTPConnection = _build_connection(
        endpoint.scheme,
        endpoint.host,
        pinned_ip,
        endpoint.port,
        min(timeout, remaining),
    )
    watchdog = None if remaining is None else _Watchdog(conn, remaining)
    try:
        conn.request(method, path, body=body, headers=request_headers)
        _keep_socket(conn)
        response = conn.getresponse()
    except (OSError, HTTPException, UnicodeError, ValueError):
        fired = watchdog is not None and watchdog.finish()
        conn.close()
        if fired:
            raise BoundaryDeadlineError("in-boundary call exceeded its deadline") from None
        # `from None`: the cause's message can carry the server's bytes or the
        # path, and a logged traceback would print it.
        raise BoundaryTransportError("in-boundary connection failed") from None
    if watchdog is not None and watchdog.finish():
        conn.close()
        raise BoundaryDeadlineError("in-boundary call exceeded its deadline")
    # The body's per-read timeout is the caller's `timeout` again, not the header remainder.
    kept = getattr(conn, "_sovra_sock", None)
    if kept is not None:
        kept.settimeout(timeout)
    return conn, response


class _Watchdog:
    """The total-deadline timer for one `_open` (FTF-H006's, on the boundary's connection):
    on expiry it marks the connection expired before aborting it, so either the abort sees
    the socket or the connection's own post-connect check sees the mark."""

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
        # FTF-H006's pinned connections always carry this event (`_build_connection`).
        cast(Any, self._conn)._deadline_expired.set()
        _abort_connection(self._conn)

    def finish(self) -> bool:
        """Stops the timer; True when it had already fired."""
        with self._lock:
            self._done = True
            expired = self._expired
        self._timer.cancel()
        return expired


def _valid_deadline(deadline: object) -> bool:
    # FTF-H012-P3-F1: `None` (no total bound) is no longer a valid deadline.
    return (
        not isinstance(deadline, bool)
        and isinstance(deadline, int | float)
        and math.isfinite(deadline)
        and deadline > 0
    )


def _perform(
    url: str,
    endpoint: BoundaryEndpoint,
    method: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = FETCH_BODY,
) -> tuple[int, dict[str, str], bytes]:
    conn, response = _open(url, endpoint, method, headers, body, timeout, deadline=deadline)
    meter = BodyMeter(lambda: _abort_connection(conn), body_budget)
    try:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
        status = response.status
        response_headers = dict(response.getheaders())
        owed = response.length or 0
    except (OSError, HTTPException, UnicodeError, ValueError):
        if meter.expired:
            raise BoundaryDeadlineError("in-boundary response exceeded its time budget") from None
        raise BoundaryTransportError("in-boundary connection failed") from None
    finally:
        meter.stop()
        conn.close()
    if meter.expired:
        raise BoundaryDeadlineError("in-boundary response exceeded its time budget")
    # read(amt) stops quietly when the peer closes early; bytes still owed under
    # the declared Content-Length mean a truncated body, never a complete one.
    if owed > 0 and len(raw) <= _MAX_RESPONSE_BYTES:
        raise BoundaryTransportError("in-boundary response ended early")
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise BoundaryTransportError("in-boundary response exceeded the size bound")
    return status, response_headers, raw


def _decide(
    boundary: PrivateBoundary,
    classification: BoundaryClassification,
    organization_profile: object,
    project_profile: object,
    job_profile: object,
    authorization: RouteAuthorization | None,
) -> EffectDecision:
    for value in (organization_profile, project_profile):
        if type(value) is not str or value not in SECURITY_PROFILE_LEVELS:
            raise InvalidBoundaryRequestError("profile is not a known security profile")
    if job_profile is not None and (
        type(job_profile) is not str or job_profile not in SECURITY_PROFILE_LEVELS
    ):
        raise InvalidBoundaryRequestError("profile is not a known security profile")
    # The boundary's own profile is a floor nobody below it can lower.
    floor = resolve_effective_security_profile(boundary.profile, cast(str, organization_profile))
    request = EffectRequest(
        surface=SURFACE_TO_EFFECT_SURFACE[classification.surface],
        destination=classification.destination,
        organization_profile=floor,
        project_profile=cast(str, project_profile),
        job_profile=job_profile,
    )
    decision = enforce_effect(request, authorization)
    if classification.endpoint is None:
        raise DestinationOutsideBoundaryError(
            "the boundary fetcher performs only declared in-boundary effects"
        )
    return decision


def _fetch(
    boundary: object,
    surface: object,
    url: object,
    *,
    organization_profile: object,
    project_profile: object,
    job_profile: object,
    authorization: object,
    method: object,
    headers: object,
    body: object,
    timeout: object,
    allow_telemetry: bool,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = FETCH_BODY,
) -> BoundaryFetchResult:
    if type(method) is not str or method not in _FETCH_METHODS:
        raise InvalidBoundaryRequestError("method is not permitted")
    if body is not None and (type(body) is not bytes or len(body) > _MAX_BODY_BYTES):
        raise InvalidBoundaryRequestError("body must be bounded bytes")
    name, endpoint, decision, request_headers = _admit(
        boundary,
        surface,
        url,
        organization_profile=organization_profile,
        project_profile=project_profile,
        job_profile=job_profile,
        authorization=authorization,
        headers=headers,
        timeout=timeout,
        allow_telemetry=allow_telemetry,
    )
    # The deadline is checked by _open, before any socket.
    if type(body_budget) is not BodyBudget:
        raise InvalidBoundaryRequestError("body_budget must be a BodyBudget")
    if body_budget.min_rate_bps is not None:
        raise InvalidBoundaryRequestError("a buffered fetch takes a total only (one read)")
    status, response_headers, raw = _perform(
        cast(str, url),
        endpoint,
        method,
        request_headers,
        body,
        cast(float, timeout),
        deadline,
        body_budget,
    )
    return BoundaryFetchResult(
        name, endpoint.name, status, MappingProxyType(response_headers), raw, decision
    )


def _admit(
    boundary: object,
    surface: object,
    url: object,
    *,
    organization_profile: object,
    project_profile: object,
    job_profile: object,
    authorization: object,
    headers: object,
    timeout: object,
    allow_telemetry: bool,
) -> tuple[str, BoundaryEndpoint, EffectDecision, dict[str, str]]:
    """Everything that decides whether an effect may happen, before any socket:
    surface, telemetry rule, classification from the boundary, FTF-0901 with the
    boundary floor. Shared by `boundary_fetch` and `open_boundary_stream`."""
    checked = _checked_boundary(boundary)
    name = _surface(surface)
    if not allow_telemetry and not _ACCEPTS_RAW_BODY[name]:
        raise RawTelemetryRefusedError("the telemetry surface accepts only content-free events")
    if type(url) is not str:
        raise InvalidBoundaryRequestError("url must be a string")
    if authorization is not None and type(authorization) is not RouteAuthorization:
        raise InvalidBoundaryRequestError("authorization must be a RouteAuthorization")
    if type(timeout) not in (int, float) or not 0 < cast(float, timeout) <= _MAX_TIMEOUT_SECONDS:
        raise InvalidBoundaryRequestError("timeout is out of range")
    request_headers = _headers(headers)
    classification = classify_destination(checked, name, url)
    decision = _decide(
        checked, classification, organization_profile, project_profile, job_profile, authorization
    )
    # `_decide` refused every undeclared destination, so the endpoint is set.
    return name, cast(BoundaryEndpoint, classification.endpoint), decision, request_headers


def boundary_fetch(
    boundary: PrivateBoundary,
    surface: str,
    url: str,
    *,
    organization_profile: str,
    project_profile: str,
    job_profile: str | None = None,
    authorization: RouteAuthorization | None = None,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = FETCH_BODY,
) -> BoundaryFetchResult:
    """Perform one in-boundary HTTP(S) effect, or raise a coded refusal before any socket.
    `deadline` bounds connect to headers and `body_budget` the (capped) body; either one
    spent is `BoundaryDeadlineError` (FTF-H012-P3-F1)."""
    try:
        return _fetch(
            boundary,
            surface,
            url,
            organization_profile=organization_profile,
            project_profile=project_profile,
            job_profile=job_profile,
            authorization=authorization,
            method=method,
            headers=headers,
            body=body,
            timeout=timeout,
            allow_telemetry=False,
            deadline=deadline,
            body_budget=body_budget,
        )
    except BOUNDARY_REFUSALS as exc:
        _record_refusal(surface, exc)
        raise


def _event_json(event: TelemetryEvent) -> bytes:
    fields: dict[str, object] = {}
    for key, value in event.fields.items():
        if type(value) is ContentRef:
            fields[key] = {"ref_id": value.ref_id, "encryption_key_id": value.encryption_key_id}
        elif hasattr(value, "isoformat"):
            fields[key] = value.isoformat()
        else:
            fields[key] = value
    return json.dumps(
        {"kind": event.kind, "fields": fields}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def send_boundary_telemetry(
    boundary: PrivateBoundary,
    url: str,
    kind: str,
    fields: Mapping[str, object],
    *,
    organization_profile: str,
    project_profile: str,
    job_profile: str | None = None,
    timeout: float = 10.0,
) -> BoundaryFetchResult:
    """Validate the event with FTF-0903 first (content refused before any socket),
    then POST its canonical JSON to a declared telemetry collector."""
    event = emit_event(kind, fields)
    return _fetch(
        boundary,
        "telemetry",
        url,
        organization_profile=organization_profile,
        project_profile=project_profile,
        job_profile=job_profile,
        authorization=None,
        method="POST",
        headers={"Content-Type": "application/json"},
        body=_event_json(event),
        timeout=timeout,
        allow_telemetry=True,
    )


def send_boundary_spans(
    boundary: PrivateBoundary,
    url: str,
    service: str,
    spans: Sequence[ExportSpan],
    *,
    organization_profile: str,
    project_profile: str,
    job_profile: str | None = None,
    timeout: float = 10.0,
) -> BoundaryFetchResult:
    """FTF-0006-F1: POST one OTLP/HTTP trace export to a declared telemetry collector. The body
    is built by `encode_spans` (each span checked as an FTF-0903 `span` event, content refused
    before any socket); an undeclared `url` is refused like every other boundary effect."""
    try:
        body = encode_spans(service, spans)
        return _fetch(
            boundary,
            "telemetry",
            url,
            organization_profile=organization_profile,
            project_profile=project_profile,
            job_profile=job_profile,
            authorization=None,
            method="POST",
            headers={"Content-Type": "application/x-protobuf"},
            body=body,
            timeout=timeout,
            allow_telemetry=True,
        )
    except BOUNDARY_REFUSALS as exc:
        _record_refusal("telemetry", exc)
        raise


# One socket read of a metered boundary stream (FTF-H012-P3-F1).
_READ_STEP = 64 * 1024


class BoundaryStream(AbstractContextManager["BoundaryStream"]):
    """An open in-boundary response whose body the caller reads in pieces.

    It went through exactly the same destination work as `boundary_fetch`:
    classification from the boundary, FTF-0901 with the boundary floor, H006
    validation, containment of every resolved address, a connection pinned to the
    validated address, and no redirect followed. Only the 1 MiB response cap does
    not apply: dataset bytes and model artifacts are this path. A read failure is
    a coded `BoundaryTransportError` without a cause chain."""

    def __init__(
        self,
        surface: str,
        endpoint_name: str,
        decision: EffectDecision,
        conn: HTTPConnection,
        response: HTTPResponse,
        body_budget: BodyBudget = STREAM_BODY,
    ) -> None:
        self.surface = surface
        self.endpoint_name = endpoint_name
        self.decision = decision
        self.status: int = response.status
        self.reason: str = response.reason
        self.headers: HTTPMessage = response.msg
        self._conn = conn
        self._response = response
        # FTF-H012-P3-F1: the body's time budget and rate floor, on every read.
        self._meter = BodyMeter(lambda: _abort_connection(conn), body_budget)

    def rebudget(self, body_budget: BodyBudget) -> None:
        """Replaces the body's budget, from now (the caller's, set right after opening)."""
        self._meter.stop()
        self._meter = BodyMeter(lambda: _abort_connection(self._conn), body_budget)

    def _metered(self, data: bytes) -> bytes:
        """Accounts one read; a read the meter cut short is never a quiet end of data."""
        try:
            # check() refuses every read once the watchdog has fired.
            self._meter.check(len(data))
        except BodyTooSlowError:
            raise BoundaryDeadlineError("in-boundary response exceeded its time budget") from None
        if not data:
            self._meter.stop()
        return data

    def _read_one(self, want: int) -> bytes:
        """One socket read (`read1`); a response object without one (a stand-in that holds its
        body in memory) is read with `read`."""
        read1 = getattr(self._response, "read1", None)
        return bytes(read1(want) if read1 is not None else self._response.read(want))

    def _read_metered(self, amt: int | None) -> bytes:
        """Reads `amt` bytes (all, for None) one socket read at a time, metering each, so a
        rate floor binds inside one large read and not only between reads."""
        parts: list[bytes] = []
        got = 0
        while amt is None or got < amt:
            want = _READ_STEP if amt is None else min(amt - got, _READ_STEP)
            try:
                chunk = self._read_one(want)
            except (OSError, HTTPException, ValueError):
                if self._meter.expired:
                    raise BoundaryDeadlineError(
                        "in-boundary response exceeded its time budget"
                    ) from None
                raise BoundaryTransportError("in-boundary read failed") from None
            self._metered(chunk)
            if not chunk:
                break
            parts.append(chunk)
            got += len(chunk)
        return b"".join(parts)

    def read(self, amt: int | None = None) -> bytes:
        if amt is None and self._response.length is not None:
            # A whole-body read of a sized body is a read of its declared size, so its
            # truncation is the sized-read rule below (FTF-H012-P3-F1).
            amt = self._response.length
        data = self._read_metered(amt)
        # http.client's read(amt) returns b"" when the peer closes early, even with
        # bytes of the declared Content-Length still owed: a truncated object would
        # pass as a complete one. That is a transport failure, not an end of data.
        # A read that comes back empty, or short of a sized request (FTF-H027-P4c), while
        # declared bytes are still owed is a cut-off connection, not the end of the data.
        if (
            (self._response.length or 0) > 0
            and amt != 0
            and (not data or (amt is not None and len(data) < amt))
        ):
            raise BoundaryTransportError("in-boundary response ended early") from None
        return data

    def close(self) -> None:
        self._meter.stop()
        # The response owns the socket file once the server answered
        # `Connection: close`; closing only the connection would leak it.
        self._response.close()
        self._conn.close()

    def __exit__(self, *_exc: object) -> None:
        self.close()


def open_boundary_stream(
    boundary: PrivateBoundary,
    surface: str,
    url: str,
    *,
    organization_profile: str,
    project_profile: str,
    job_profile: str | None = None,
    authorization: RouteAuthorization | None = None,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    caller_policy: ConnectionPolicy | None = None,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = STREAM_BODY,
) -> BoundaryStream:
    """Open one in-boundary HTTP(S) exchange and hand back the response stream,
    or raise a coded refusal before any socket. The caller closes the stream.
    `deadline`: one total budget for connect, TLS, status line and headers (`_open`);
    `body_budget`: the body's (FTF-H012-P3-F1). A caller streaming a large body passes its
    own budget with a rate floor."""
    try:
        return _open_stream(
            boundary,
            surface,
            url,
            organization_profile=organization_profile,
            project_profile=project_profile,
            job_profile=job_profile,
            authorization=authorization,
            method=method,
            headers=headers,
            body=body,
            timeout=timeout,
            caller_policy=caller_policy,
            deadline=deadline,
            body_budget=body_budget,
        )
    except BOUNDARY_REFUSALS as exc:
        _record_refusal(surface, exc)
        raise


def _open_stream(
    boundary: PrivateBoundary,
    surface: str,
    url: str,
    *,
    organization_profile: str,
    project_profile: str,
    job_profile: str | None,
    authorization: RouteAuthorization | None,
    method: str,
    headers: dict[str, str] | None,
    body: bytes | None,
    timeout: float,
    caller_policy: ConnectionPolicy | None,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = STREAM_BODY,
) -> BoundaryStream:
    if type(method) is not str or method not in _STREAM_METHODS:
        raise InvalidBoundaryRequestError("method is not permitted")
    if body is not None and type(body) is not bytes:
        raise InvalidBoundaryRequestError("body must be bytes")
    if caller_policy is not None and type(caller_policy) is not ConnectionPolicy:
        raise InvalidBoundaryRequestError("caller_policy must be a ConnectionPolicy")
    # The deadline is checked by _open, before any socket.
    if type(body_budget) is not BodyBudget:
        raise InvalidBoundaryRequestError("body_budget must be a BodyBudget")
    name, endpoint, decision, request_headers = _admit(
        boundary,
        surface,
        url,
        organization_profile=organization_profile,
        project_profile=project_profile,
        job_profile=job_profile,
        authorization=authorization,
        headers=headers,
        timeout=timeout,
        allow_telemetry=False,
    )
    conn, response = _open(
        url, endpoint, method, request_headers, body, float(timeout), caller_policy, deadline
    )
    return BoundaryStream(name, endpoint.name, decision, conn, response, body_budget)


def boundary_profiles(boundary: PrivateBoundary) -> dict[str, Any]:
    """The boundary's own profile for organization, project and job: the floor a
    call site without its own request context passes (a stricter request-time
    profile can only tighten it)."""
    checked = _checked_boundary(boundary)
    return {
        "organization_profile": checked.profile,
        "project_profile": checked.profile,
        "job_profile": checked.profile,
    }


_RUNTIME: dict[str, PrivateBoundary | None] = {}


def runtime_private_boundary() -> PrivateBoundary | None:
    """The process's boundary, loaded once from the file `SOVRA_PRIVATE_BOUNDARY`
    names. Unset: None, and routed calls work as before -- a state that is never
    reported as qualified. Set: a missing, unreadable or invalid manifest raises
    `InvalidBoundaryManifestError` (fail closed at start), never None."""
    if "boundary" not in _RUNTIME:
        path = os.environ.get(BOUNDARY_ENV_VAR)
        try:
            # Set but empty is a misconfiguration, not "unset": fail closed on it too.
            _RUNTIME["boundary"] = None if path is None else load_private_boundary(path)
        except InvalidBoundaryManifestError as exc:
            # FTF-H027-P3c-2: this is the one place the manifest is loaded, so a manifest
            # that does not load is recorded here, once for each operation it refuses
            # (nothing is cached, so the next operation loads, fails and records again).
            # Content-free: the code only, never the path or the manifest's text.
            _record_manifest_invalid(exc)
            raise
    return _RUNTIME["boundary"]


class BoundaryURLResponse(AbstractContextManager["BoundaryURLResponse"]):
    """The slice of `http.client.HTTPResponse` urllib callers read (`status`,
    `headers`, `read`, `close`, context manager), over a `BoundaryStream`. A transport
    failure mid-read surfaces as `OSError`, as it would on the urllib path."""

    def __init__(self, stream: BoundaryStream) -> None:
        self._stream = stream
        self.status = stream.status
        self.headers = stream.headers

    def read(self, amt: int | None = None) -> bytes:
        try:
            return self._stream.read(amt)
        except BoundaryDeadlineError:
            # An `OSError`, as urllib callers expect, and a `TimeoutError` so a caller can
            # tell "too slow" from a failed read.
            raise TimeoutError("in-boundary read exceeded its time budget") from None
        except BoundaryTransportError:
            raise OSError("in-boundary read failed") from None

    def close(self) -> None:
        self._stream.close()

    def __exit__(self, *_exc: object) -> None:
        self.close()


_MAX_ERROR_BODY_BYTES = 64 * 1024


def _refuse_if_plain_deadline_fired(conn: HTTPConnection) -> None:
    """A deadline that ran out while there was no socket yet (a slow name lookup) is honoured
    as soon as the socket exists: the connection is closed and the call fails."""
    fired = getattr(conn, "_sovra_fired", None)
    if fired is not None and fired.is_set():
        # urllib's opener closes the connection on this error.
        raise OSError("call deadline exceeded before the connection was established")


class _KeptHTTPConnection(HTTPConnection):
    """An HTTP connection that keeps its socket after the response takes it over, so a
    watchdog can still shut it down (FTF-H012-P3-F2)."""

    def connect(self) -> None:
        super().connect()
        _keep_socket(self)
        _refuse_if_plain_deadline_fired(self)


class _KeptHTTPSConnection(HTTPSConnection):
    """`_KeptHTTPConnection` over TLS: the kept socket is the wrapped one."""

    def connect(self) -> None:
        super().connect()
        _keep_socket(self)
        _refuse_if_plain_deadline_fired(self)


def _plain_deadline_error() -> urllib.error.URLError:
    return urllib.error.URLError(TimeoutError("call exceeded its deadline"))


class _PlainURLResponse(AbstractContextManager["_PlainURLResponse"]):
    """urllib's response on the no-boundary path, its body read under the caller's
    `BodyBudget` one socket read at a time (FTF-H012-P3-F2). A body past its budget is a
    `TimeoutError`, as on the boundary path; a sized body cut short is `IncompleteRead`, as
    urllib's own `read` raises. Everything else is urllib's response unchanged."""

    def __init__(self, response: HTTPResponse, meter: BodyMeter) -> None:
        self._response = response
        self._meter = meter

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def read(self, amt: int | None = None) -> bytes:
        # As urllib's own `read`: a whole read of a sized body raises IncompleteRead when it is
        # cut short, a sized `read(n)` returns what arrived (its caller checks the length).
        whole = amt is None
        parts: list[bytes] = []
        got = 0
        while amt is None or got < amt:
            want = _READ_STEP if amt is None else min(amt - got, _READ_STEP)
            try:
                chunk = self._response.read1(want)
            except (OSError, HTTPException):
                if self._meter.expired:
                    raise TimeoutError("read exceeded its time budget") from None
                raise
            try:
                self._meter.check(len(chunk))
            except BodyTooSlowError:
                raise TimeoutError("read exceeded its time budget") from None
            if not chunk:
                self._meter.stop()
                break
            parts.append(chunk)
            got += len(chunk)
        data = b"".join(parts)
        if whole and (self._response.length or 0) > 0:
            raise IncompleteRead(data, self._response.length)
        return data

    def close(self) -> None:
        self._meter.stop()
        self._response.close()

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _plain_urlopen(
    request: urllib.request.Request, *, timeout: float, deadline: float, body_budget: BodyBudget
) -> _PlainURLResponse:
    """`urllib.request.urlopen` with the FTF-H012-P3-F2 bounds (see `urlopen_in_boundary`)."""
    if not _valid_deadline(deadline):
        raise InvalidBoundaryRequestError("deadline must be a positive finite number")
    if type(body_budget) is not BodyBudget:
        raise InvalidBoundaryRequestError("body_budget must be a BodyBudget")
    opened: list[HTTPConnection] = []
    fired = threading.Event()

    def kept(cls: type[HTTPConnection]) -> Any:
        def make(host: str, **kwargs: Any) -> HTTPConnection:
            conn = cls(host, **kwargs)
            conn._sovra_fired = fired  # type: ignore[attr-defined]
            opened.append(conn)
            return conn

        return make

    class _HTTP(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request) -> HTTPResponse:
            return self.do_open(kept(_KeptHTTPConnection), req)

    class _HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> HTTPResponse:
            return self.do_open(kept(_KeptHTTPSConnection), req, context=self._context)  # type: ignore[attr-defined]

    def abort_all() -> None:
        for conn in list(opened):
            _abort_connection(conn)

    # The watchdog and the caller decide under one lock: either the watchdog fires (and
    # aborts) before the caller finishes the header phase, or it never fires at all.
    lock = threading.Lock()
    finished = [False]

    def expire() -> None:
        with lock:
            if finished[0]:
                return
            fired.set()
            abort_all()

    def finish() -> bool:
        with lock:
            finished[0] = True
        watchdog.cancel()
        return fired.is_set()

    watchdog = threading.Timer(deadline, expire)
    watchdog.daemon = True
    watchdog.start()
    opener = urllib.request.build_opener(_HTTP(), _HTTPS())
    try:
        response = opener.open(request, timeout=min(timeout, deadline))
    except BaseException:
        if finish():
            raise _plain_deadline_error() from None
        raise
    if finish():
        response.close()
        raise _plain_deadline_error()
    # The body's reads wait up to the caller's own `timeout` again, not the header remainder.
    kept_sock = getattr(opened[-1], "_sovra_sock", None) if opened else None
    if kept_sock is not None:
        kept_sock.settimeout(timeout)
    return _PlainURLResponse(response, BodyMeter(abort_all, body_budget))


def urlopen_in_boundary(
    request: urllib.request.Request,
    *,
    boundary: PrivateBoundary | None,
    surface: str,
    timeout: float,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = STREAM_BODY,
) -> Any:
    """`urllib.request.urlopen` for code that has one, through the declared boundary.

    No boundary: urllib's own opener (proxies, redirects, error answers as before), bounded
    like every other outbound call (FTF-H012-P3-F2): `deadline` covers connect to headers and
    a watchdog aborts the socket when it is spent, the body is read under `body_budget`, and
    an invalid deadline or budget is refused before any socket. With one: `open_boundary_stream` on
    `surface` at the boundary's own profile, and the urllib error shapes kept so every
    caller's handling is unchanged -- a non-2xx answer (redirects included: none is
    followed off the declared endpoint) raises `urllib.error.HTTPError`, a failed
    connection `urllib.error.URLError`. A boundary refusal is never one of those: it
    raises its own coded error (`PrivacyBoundaryError` or FTF-0901's), so it can never
    be read or retried as an outage."""
    if boundary is None:
        return _plain_urlopen(request, timeout=timeout, deadline=deadline, body_budget=body_budget)
    headers = {k: v for k, v in request.header_items() if k.lower() != "host"}
    try:
        stream = open_boundary_stream(
            boundary,
            surface,
            request.full_url,
            method=request.get_method(),
            headers=headers,
            body=cast("bytes | None", request.data),
            timeout=timeout,
            deadline=deadline,
            body_budget=body_budget,
            **boundary_profiles(boundary),
        )
    except BoundaryDeadlineError:
        raise urllib.error.URLError(
            TimeoutError("in-boundary call exceeded its deadline")
        ) from None
    except BoundaryTransportError:
        raise urllib.error.URLError("in-boundary connection failed") from None
    if stream.status >= 300:
        try:
            # FTF-H027-P4c: an error answer is read only up to a small bound -- a declared
            # endpoint cannot make the caller hold an unbounded error body in memory.
            body = stream.read(_MAX_ERROR_BODY_BYTES)
        except BoundaryTransportError:
            body = b""
        finally:
            stream.close()
        raise urllib.error.HTTPError(
            request.full_url, stream.status, stream.reason, stream.headers, io.BytesIO(body)
        )
    return BoundaryURLResponse(stream)


def _open_for_caller(
    boundary: PrivateBoundary,
    surface: str,
    url: str,
    policy: ConnectionPolicy,
    method: str,
    headers: dict[str, str] | None,
    body: bytes | None,
    timeout: float,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = STREAM_BODY,
) -> BoundaryStream:
    """The H006-shaped entry for both caller variants (FTF-H027-P4c): the caller's policy
    shapes the URL and must admit the pinned address, then the boundary opens the exchange.
    A refusal is H006's `OutboundPolicyError` (a denial, never an outage); a failed
    connection is `OutboundGuardError`."""
    validate_url_shape(url, policy)
    try:
        return open_boundary_stream(
            boundary,
            surface,
            url,
            method=method,
            headers={k: v for k, v in (headers or {}).items() if k.lower() != "host"},
            body=body,
            timeout=timeout,
            caller_policy=policy,
            deadline=deadline,
            body_budget=body_budget,
            **boundary_profiles(boundary),
        )
    except BoundaryDeadlineError:
        exc = OutboundGuardError("in-boundary call exceeded its deadline")
        exc.deadline_expired = True
        raise exc from None
    except BoundaryTransportError:
        raise OutboundGuardError("in-boundary connection failed") from None
    except (PrivacyBoundaryError, SecurityProfileEnforcementError):
        raise OutboundPolicyError("destination is outside the declared private boundary") from None


class BoundaryGuardedStream(AbstractContextManager["BoundaryGuardedStream"]):
    """`GuardedStreamResponse`'s interface over an in-boundary stream (FTF-H027-P4c):
    `status`, `headers`, `final_url`, incremental `read_chunk`, idempotent `close`. A
    chunk read that fails, or a stream that ends while declared bytes are still owed, is
    an `OutboundGuardError` (a failed fetch), never a quiet end of data."""

    def __init__(self, stream: BoundaryStream, url: str) -> None:
        self._stream = stream
        # `GuardedStreamResponse._connection`'s counterpart: a caller that bounds each read
        # by its own remaining budget sets the socket timeout through it (FTF-H027-P4c-B).
        self._connection = stream._conn
        self.status = stream.status
        self.headers = dict(stream.headers.items())
        self.final_url = url
        self._closed = False

    def read_chunk(self, size: int = 4096) -> bytes:
        if self._closed:
            return b""
        response = self._stream._response
        meter = self._stream._meter
        try:
            data = response.read1(size)
        except OSError:
            # A socket failure (timeout, reset, TLS) reaches the caller exactly as it does on
            # the plain path, so the caller's own classification is unchanged -- unless the
            # meter shut the socket down, which is a body past its budget (FTF-H012-P3-F1).
            if meter.expired:
                raise BodyTooSlowError("the response body exceeded its time budget") from None
            raise
        except (HTTPException, ValueError):
            if meter.expired:
                raise BodyTooSlowError("the response body exceeded its time budget") from None
            raise StreamCutError("in-boundary stream read failed") from None
        # A read the meter cut short is never a quiet end of data: check() refuses every read
        # once the watchdog has fired (FTF-H012-P3-F1).
        meter.check(len(data))
        if not data and size != 0 and (response.length or 0) > 0:
            raise StreamCutError("in-boundary stream ended before its declared length")
        if not data:
            meter.stop()
        return data

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stream.close()

    def __exit__(self, *_exc_info: object) -> None:
        self.close()


def guarded_stream_fetch_in_boundary(
    url: str,
    policy: ConnectionPolicy,
    *,
    surface: str,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = STREAM_BODY,
) -> Any:
    """FTF-H006 `guarded_stream_fetch` through the process boundary (FTF-H027-P4c). No
    boundary: `guarded_stream_fetch` itself, unchanged. With one: the caller's H006 policy
    shapes the URL and must admit the pinned address, the request goes through
    `open_boundary_stream` on `surface` (no redirect is ever followed), and the open
    response is handed back as a `BoundaryGuardedStream`. A refusal is H006's
    `OutboundPolicyError`, a failed connection `OutboundGuardError`."""
    boundary = runtime_private_boundary()
    if boundary is None:
        return guarded_stream_fetch(
            url,
            policy,
            method=method,
            headers=headers,
            body=body,
            timeout=timeout,
            deadline=deadline,
            body_budget=body_budget,
        )
    if not _valid_deadline(deadline):
        # The plain path's own error for a malformed deadline, before any socket.
        raise OutboundGuardError("deadline must be a positive finite number of seconds")
    # FTF-H027-P4c-B: the deadline is enforced through the boundary by the same watchdog
    # as on the plain path (`_open`), never dropped to a per-read timeout.
    if type(body_budget) is not BodyBudget:
        raise OutboundGuardError("body_budget must be a BodyBudget")
    stream = _open_for_caller(
        boundary, surface, url, policy, method, headers, body, timeout, deadline
    )
    # The body's own budget from here on (FTF-H012-P3-F1); the header phase was `deadline`.
    stream.rebudget(body_budget)
    return BoundaryGuardedStream(stream, url)


def guarded_fetch_in_boundary(
    url: str,
    policy: ConnectionPolicy,
    *,
    surface: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
    max_bytes: int | None = None,
    deadline: float = HEADER_DEADLINE_S,
    body_budget: BodyBudget = FETCH_BODY,
) -> GuardedResponse:
    """FTF-H006 `guarded_fetch`'s signature and result, through the process boundary.

    No process boundary (`SOVRA_PRIVATE_BOUNDARY` unset): `guarded_fetch` itself,
    unchanged. With one: the caller's own H006 policy still shapes the URL (scheme,
    port, userinfo), then the request goes through `open_boundary_stream` on `surface`
    and the body is read whole, or up to the caller's `max_bytes` (FTF-H027-P4c). The
    caller's policy must also admit the address the boundary pinned. A refusal
    maps to H006's `OutboundPolicyError` (a policy denial, never an outage) and a
    transport failure to `OutboundGuardError`, so callers keep their handling."""
    if type(body_budget) is not BodyBudget:
        raise OutboundGuardError("body_budget must be a BodyBudget")
    if body_budget.min_rate_bps is not None:
        raise OutboundGuardError("a non-stream fetch takes a total only (size it from the body)")
    check_max_bytes(max_bytes)
    boundary = runtime_private_boundary()
    if boundary is None:
        return guarded_fetch(
            url,
            policy,
            method=method,
            headers=headers,
            body=body,
            timeout=timeout,
            max_bytes=max_bytes,
            deadline=deadline,
            body_budget=body_budget,
        )
    stream = _open_for_caller(
        boundary, surface, url, policy, method, headers, body, timeout, deadline, body_budget
    )
    try:
        with stream:
            data = read_capped(stream.read, max_bytes)
            return GuardedResponse(
                status=stream.status,
                headers=dict(stream.headers.items()),
                body=data,
                final_url=url,
            )
    except (BoundaryDeadlineError, BodyTooSlowError):
        raise BodyTooSlowError("in-boundary response exceeded its time budget") from None
    except BoundaryTransportError:
        raise OutboundGuardError("in-boundary read failed") from None
