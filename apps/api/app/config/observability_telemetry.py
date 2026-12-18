"""FTF-0006-F1 -- OpenTelemetry traces and a Prometheus endpoint for the API (§4, §11-12, §65.4).

FTF-0006 shipped a standard-library seam (observability_foundation.py). This module is the real
exporter the release plan's Deliver list names ("OpenTelemetry", "Prometheus endpoints"):

* Traces. `ObservabilityMiddleware` opens one OpenTelemetry server span per HTTP request
  (opentelemetry-sdk, sampler ALWAYS_ON). Spans are exported over OTLP/HTTP only when
  `OTEL_EXPORTER_OTLP_ENDPOINT` is set, and only as content-free fields: `BoundarySpanExporter`
  turns each finished span into an `otlp_spans.ExportSpan` (ids, a name from a closed set,
  timestamps, ok/error, an error code) and nothing else the SDK recorded.
* Egress. Trace export is outbound egress on the private boundary's `telemetry` surface. Under an
  enforced boundary (`SOVRA_PRIVATE_BOUNDARY` set) the endpoint must be a declared `telemetry`
  endpoint, or the API refuses to start (`TelemetryEndpointNotPermittedError`, typed and
  visible), and every export goes through `privacy_boundary.send_boundary_spans`. With no
  boundary, the export goes through `guarded_fetch_in_boundary`, which is then the FTF-H006
  outbound guard itself, under a policy
  that admits exactly the configured endpoint's port (and its own address, when that address is a
  private or loopback literal). Settings this module does not honour
  (`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, a protocol other than http/protobuf, extra export
  headers) stop the start instead of being silently ignored.
* Incoming `traceparent`. A client writes it, so it is used for correlation only: it may name the
  parent of the server span, and nothing else reads it (no identity, no authorization, no
  sampling decision: the client's sampled flag is ignored, the server always records). The parse
  is capped: exactly one header of exactly 55 characters, version 00, lower-case hex, non-zero
  ids. Anything else starts a fresh trace and counts one `sovra_traceparent_rejected_total`; a
  request is never refused or failed because of it. `tracestate` and `baggage` are never read.
* Metrics. One Prometheus registry per app with closed label sets: the HTTP method from a fixed
  list, the matched route's template from the app's own routes (never the raw path), the status
  class. A value outside its set is counted as `other`/`unmatched` and in
  `sovra_metric_labels_refused_total`. The registry is served by a separate listener on
  `SOVRA_METRICS_BIND` (default `127.0.0.1:9464`), never on the public app, and the address must
  be a loopback literal: placement choice (Control-plane ruling 2026-12-17) -- loopback only in
  compose and the chart until a scraper exists; exposing it needs a NetworkPolicy task.

Errors raised at start carry a stable `code` and a constant message that never echoes a value.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import NonRecordingSpan, SpanContext, SpanKind, StatusCode, TraceFlags
from packages.security.otlp_spans import ExportSpan, InvalidExportSpanError, encode_spans
from packages.security.outbound_guard import OutboundGuardError, OutboundPolicyError
from packages.security.privacy_boundary import (
    BOUNDARY_REFUSALS,
    BoundaryTransportError,
    boundary_profiles,
    classify_destination,
    guarded_fetch_in_boundary,
    send_boundary_spans,
)
from packages.security.url_policy import ConnectionPolicy
from prometheus_client import CollectorRegistry, Counter, Histogram, start_http_server

__all__ = [
    "METRICS_BIND_ENV",
    "OTLP_ENDPOINT_ENV",
    "SERVICE_NAME",
    "TelemetryConfigError",
    "TelemetryEndpointInvalidError",
    "TelemetryEndpointNotPermittedError",
    "TelemetrySettingUnsupportedError",
    "MetricsBindRefusedError",
    "MetricsListenerUnavailableError",
    "Observability",
    "ObservabilityMiddleware",
    "BoundarySpanExporter",
    "configure_observability",
    "parse_metrics_bind",
    "parse_traceparent",
    "require_telemetry_endpoint_in_boundary",
    "traces_url",
]

_log = logging.getLogger("sovra.api.observability")

SERVICE_NAME = "sovra-api"
OTLP_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
METRICS_BIND_ENV = "SOVRA_METRICS_BIND"
DEFAULT_METRICS_BIND = "127.0.0.1:9464"
TELEMETRY_SURFACE = "telemetry"
# OTLP settings this exporter does not honour: set, they stop the start (never silently ignored).
_UNSUPPORTED_OTLP_SETTINGS = (
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
)
_PROTOCOL_ENV = "OTEL_EXPORTER_OTLP_PROTOCOL"
_MAX_URL = 2048
_EXPORT_TIMEOUT_S = 10.0
_EXPORT_MAX_RESPONSE = 64 * 1024

# W3C trace-context, capped: one header, exactly this shape and length (version 00 only).
TRACEPARENT_LENGTH = 55
_TRACEPARENT_RE = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}")
TRACEPARENT_REJECTIONS = ("oversize", "malformed", "duplicate", "zero_id")
_ZERO_TRACE_ID = "00000000000000000000000000000000"
_ZERO_SPAN_ID = "0000000000000000"

HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
STATUS_CLASSES = ("1xx", "2xx", "3xx", "4xx", "5xx")
EXPORT_OUTCOMES = ("exported", "refused", "failed", "invalid")
UNMATCHED_ROUTE = "unmatched"
OTHER = "other"


class TelemetryConfigError(RuntimeError):
    """Base of the start-time refusals. Content-free: names no host, URL or value."""

    code = "telemetry_config_invalid"
    message = "the telemetry configuration is invalid"

    def __init__(self) -> None:
        super().__init__(self.message)


class TelemetryEndpointInvalidError(TelemetryConfigError):
    code = "telemetry_endpoint_invalid"
    message = "the OTLP endpoint is not an absolute http(s) URL without credentials"


class TelemetryEndpointNotPermittedError(TelemetryConfigError):
    """The OTLP endpoint is not a declared `telemetry` endpoint of the enforced boundary."""

    code = "telemetry_endpoint_not_permitted_by_private_boundary"
    message = "the OTLP endpoint is not permitted by the private boundary"


class TelemetrySettingUnsupportedError(TelemetryConfigError):
    code = "telemetry_setting_unsupported"
    message = "an OTLP setting this exporter does not honour is set"


class MetricsListenerUnavailableError(TelemetryConfigError):
    """The loopback metrics address is already in use (another process or API worker holds it)."""

    code = "metrics_listener_unavailable"
    message = "the metrics listener address is already in use"


class MetricsBindRefusedError(TelemetryConfigError):
    code = "metrics_bind_not_loopback"
    message = "the metrics listener address must be a loopback literal with a port"


# --- configuration (pure) ---------------------------------------------------------------------


def traces_url(endpoint: object) -> str:
    """The OTLP/HTTP traces URL for `OTEL_EXPORTER_OTLP_ENDPOINT` (the base, `/v1/traces`
    appended, per the OTLP exporter specification), or `TelemetryEndpointInvalidError`."""
    if type(endpoint) is not str:
        raise TelemetryEndpointInvalidError()
    # The scheme exactly as written, lower case (the boundary compares it exactly).
    if len(endpoint) > _MAX_URL or not endpoint.startswith(("http://", "https://")):
        raise TelemetryEndpointInvalidError()
    if any(ch.isspace() or not ch.isprintable() for ch in endpoint):
        raise TelemetryEndpointInvalidError()
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        raise TelemetryEndpointInvalidError() from None
    if not parts.hostname or "@" in parts.netloc or parts.query or parts.fragment or port == 0:
        raise TelemetryEndpointInvalidError()
    return f"{endpoint.rstrip('/')}/v1/traces"


def require_telemetry_endpoint_in_boundary(url: str, boundary: Any) -> None:
    """Raise `TelemetryEndpointNotPermittedError` when a private boundary is enforced and the
    traces `url` is not a declared `telemetry` endpoint (exact scheme, host and port). No
    boundary checks nothing here. Pure: no DNS lookup, no socket."""
    if boundary is None:
        return
    if classify_destination(boundary, TELEMETRY_SURFACE, url).endpoint is None:
        raise TelemetryEndpointNotPermittedError()


def parse_metrics_bind(value: object) -> tuple[str, int]:
    """`host:port` (IPv6 as `[::1]:port`) with a loopback literal host and a port 0..65535 (0:
    an ephemeral port, for tests), or `MetricsBindRefusedError`."""
    if type(value) is not str:
        raise MetricsBindRefusedError()
    match = re.fullmatch(r"\[([0-9a-fA-F:.]+)\]:([0-9]{1,5})|([0-9.]+):([0-9]{1,5})", value)
    if match is None:
        raise MetricsBindRefusedError()
    host = match.group(1) or match.group(3)
    port = int(match.group(2) or match.group(4))
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise MetricsBindRefusedError() from None
    # Plain loopback only: an IPv4-mapped spelling (::ffff:127.0.0.1) is refused too.
    mapped = isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None
    if not address.is_loopback or mapped or port > 65535:
        raise MetricsBindRefusedError()
    return host, port


def parse_traceparent(headers: Sequence[tuple[bytes, bytes]]) -> tuple[str, str] | str | None:
    """The (trace id, parent span id) of a valid incoming `traceparent`; None when absent; else
    the rejection reason (one of TRACEPARENT_REJECTIONS). Never raises: it never fails a request."""
    values = [value for name, value in headers if name.lower() == b"traceparent"]
    if not values:
        return None
    if len(values) > 1:
        return "duplicate"
    raw = values[0]
    if len(raw) > TRACEPARENT_LENGTH:
        return "oversize"
    # shorter than TRACEPARENT_LENGTH is malformed: the full-match pattern is exactly that long
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return "malformed"
    match = _TRACEPARENT_RE.fullmatch(text)
    if match is None:
        return "malformed"
    if match.group(1) == _ZERO_TRACE_ID or match.group(2) == _ZERO_SPAN_ID:
        return "zero_id"
    return match.group(1), match.group(2)


# --- metrics ----------------------------------------------------------------------------------


class _Metrics:
    """The app's Prometheus registry. Every label value is checked against its closed set."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.requests = Counter(
            "sovra_http_server_requests",
            "HTTP requests the API answered.",
            ("method", "route", "status_class"),
            registry=self.registry,
        )
        self.duration = Histogram(
            "sovra_http_server_request_duration_seconds",
            "Time to answer an HTTP request.",
            ("method", "route"),
            registry=self.registry,
        )
        self.labels_refused = Counter(
            "sovra_metric_labels_refused",
            "Label values outside their closed set (recorded as other/unmatched).",
            ("metric",),
            registry=self.registry,
        )
        self.traceparent_rejected = Counter(
            "sovra_traceparent_rejected",
            "Incoming traceparent headers ignored (a fresh trace was started).",
            ("reason",),
            registry=self.registry,
        )
        self.export_batches = Counter(
            "sovra_trace_export_batches",
            "OTLP trace export attempts by outcome.",
            ("outcome",),
            registry=self.registry,
        )
        self._routes: frozenset[str] = frozenset()
        for reason in TRACEPARENT_REJECTIONS:
            self.traceparent_rejected.labels(reason=reason)
        for outcome in EXPORT_OUTCOMES:
            self.export_batches.labels(outcome=outcome)

    def set_routes(self, routes: frozenset[str]) -> None:
        self._routes = routes

    def _closed(
        self,
        metric: str,
        value: str,
        allowed: frozenset[str] | tuple[str, ...],
        fallback: str = OTHER,
    ) -> str:
        if value in allowed:
            return value
        self.labels_refused.labels(metric=metric).inc()
        return fallback

    def observe_request(self, method: str, route: str | None, status: int, seconds: float) -> None:
        method_label = self._closed("method", method, HTTP_METHODS)
        route_label = (
            UNMATCHED_ROUTE
            if route is None
            else self._closed("route", route, self._routes, UNMATCHED_ROUTE)
        )
        status_label = self._closed("status_class", f"{status // 100}xx", STATUS_CLASSES)
        self.requests.labels(
            method=method_label, route=route_label, status_class=status_label
        ).inc()
        self.duration.labels(method=method_label, route=route_label).observe(seconds)

    def traceparent_ignored(self, reason: str) -> None:
        self.traceparent_rejected.labels(
            reason=self._closed("reason", reason, TRACEPARENT_REJECTIONS)
        ).inc()

    def exported(self, outcome: str) -> None:
        self.export_batches.labels(outcome=self._closed("outcome", outcome, EXPORT_OUTCOMES)).inc()


# --- export -----------------------------------------------------------------------------------

_ERROR_CODE_ATTRIBUTE = "sovra.error_code"
_DEFAULT_PORTS = {"https": 443, "http": 80}
_EXPORTED = "exported"


def _export_span(span: ReadableSpan) -> ExportSpan:
    context = span.get_span_context()
    if context is None or span.start_time is None or span.end_time is None:
        raise InvalidExportSpanError()
    parent = span.parent
    error_code = (span.attributes or {}).get(_ERROR_CODE_ATTRIBUTE)
    return ExportSpan(
        trace_id=f"{context.trace_id:032x}",
        span_id=f"{context.span_id:016x}",
        parent_span_id=None if parent is None else f"{parent.span_id:016x}",
        name=span.name,
        kind="server" if span.kind is SpanKind.SERVER else "internal",
        start_unix_nano=span.start_time,
        end_unix_nano=span.end_time,
        status="error" if span.status.status_code is StatusCode.ERROR else "ok",
        error_code=error_code if isinstance(error_code, str) else None,
    )


def _guard_policy(url: str) -> ConnectionPolicy:
    """FTF-H006 policy for an unbounded process: the endpoint's own scheme and port, and its own
    address when that is a private or loopback literal (never a range, never metadata)."""
    parts = urlsplit(url)
    port = parts.port or _DEFAULT_PORTS.get(parts.scheme, 80)
    allow: tuple[Any, ...] = ()
    try:
        address = ipaddress.ip_address(parts.hostname or "")
    except ValueError:
        address = None
    # Never a link-local (cloud metadata) literal, whatever the guard itself does with it.
    if (
        address is not None
        and (address.is_private or address.is_loopback)
        and not address.is_link_local
    ):
        allow = (ipaddress.ip_network(f"{address}/{address.max_prefixlen}"),)
    return ConnectionPolicy(
        name="otlp-trace-export",
        allowed_schemes=frozenset({parts.scheme}),
        allowed_ports=frozenset({port}),
        explicit_private_allowlist=allow,
    )


class BoundarySpanExporter(SpanExporter):
    """OTLP/HTTP export of content-free spans: through the boundary's telemetry surface when one
    is enforced, else through the H006 outbound guard. Every outcome is counted (a refused or
    failed export stays visible, never reported as exported)."""

    def __init__(self, url: str, boundary: Any, metrics: _Metrics) -> None:
        self._url = url
        self._boundary = boundary
        self._metrics = metrics
        self._policy = _guard_policy(url)

    def _send(self, spans: Sequence[ExportSpan]) -> int:
        if self._boundary is not None:
            return send_boundary_spans(
                self._boundary,
                self._url,
                SERVICE_NAME,
                spans,
                timeout=_EXPORT_TIMEOUT_S,
                **boundary_profiles(self._boundary),
            ).status
        # No boundary in this process: `guarded_fetch_in_boundary` is then the H006 guard itself.
        return guarded_fetch_in_boundary(
            self._url,
            self._policy,
            surface=TELEMETRY_SURFACE,
            method="POST",
            headers={"Content-Type": "application/x-protobuf"},
            body=encode_spans(SERVICE_NAME, spans),
            timeout=_EXPORT_TIMEOUT_S,
            max_bytes=_EXPORT_MAX_RESPONSE,
        ).status

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            status = self._send([_export_span(span) for span in spans])
        except InvalidExportSpanError:
            outcome = "invalid"
        except BoundaryTransportError:
            outcome = "failed"
        except BOUNDARY_REFUSALS:
            outcome = "refused"
        except OutboundPolicyError:
            outcome = "refused"
        except OutboundGuardError:
            outcome = "failed"
        else:
            outcome = _EXPORTED if 200 <= status < 300 else "failed"
        self._metrics.exported(outcome)
        if outcome is _EXPORTED:
            return SpanExportResult.SUCCESS
        _log.warning("trace export %s", outcome)
        return SpanExportResult.FAILURE


# --- the app-facing handle --------------------------------------------------------------------


@dataclass
class Observability:
    """Everything one API app instance owns for telemetry."""

    metrics_bind: tuple[str, int]
    traces_url: str | None
    boundary: Any
    metrics: _Metrics = field(default_factory=_Metrics)
    tracer_provider: TracerProvider | None = None
    metrics_address: tuple[str, int] | None = None
    _server: Any = None
    _thread: threading.Thread | None = None

    def __post_init__(self) -> None:
        if self.traces_url is not None:
            self.tracer_provider = TracerProvider(sampler=ALWAYS_ON)
            self.tracer_provider.add_span_processor(
                BatchSpanProcessor(
                    BoundarySpanExporter(self.traces_url, self.boundary, self.metrics),
                    schedule_delay_millis=1000,
                )
            )

    @property
    def tracer(self) -> otel_trace.Tracer | None:
        if self.tracer_provider is None:
            return None
        return self.tracer_provider.get_tracer("sovra.api")

    def start(self, routes: frozenset[str]) -> None:
        """Serve the registry on the loopback listener (app start)."""
        self.metrics.set_routes(routes)
        host, port = self.metrics_bind
        try:
            server, thread = start_http_server(port, addr=host, registry=self.metrics.registry)
        except OSError:
            raise MetricsListenerUnavailableError() from None
        self._server, self._thread = server, thread
        # The address the socket is actually bound to (proofs check it is the loopback host).
        self.metrics_address = (str(server.server_address[0]), server.server_port)
        _log.info("metrics listener on loopback port %d", server.server_port)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self.tracer_provider is not None:
            self.tracer_provider.shutdown()

    def lifespan(self, routes: Callable[[], frozenset[str]]) -> Callable[[Any], Any]:
        @asynccontextmanager
        async def _lifespan(_app: Any) -> AsyncIterator[None]:
            self.start(routes())
            try:
                yield
            finally:
                self.stop()

        return _lifespan


def configure_observability(boundary: Any, env: Mapping[str, str] | None = None) -> Observability:
    """Read and check the telemetry settings at start. Raises a `TelemetryConfigError` subclass
    (typed, content-free) on anything it would otherwise have to ignore or guess."""
    source = os.environ if env is None else env
    if any(source.get(name) for name in _UNSUPPORTED_OTLP_SETTINGS):
        raise TelemetrySettingUnsupportedError()
    if source.get(_PROTOCOL_ENV, "http/protobuf") != "http/protobuf":
        raise TelemetrySettingUnsupportedError()
    bind = parse_metrics_bind(source.get(METRICS_BIND_ENV, DEFAULT_METRICS_BIND))
    endpoint = source.get(OTLP_ENDPOINT_ENV)
    url = None
    if endpoint is not None:
        url = traces_url(endpoint)
        require_telemetry_endpoint_in_boundary(url, boundary)
    return Observability(metrics_bind=bind, traces_url=url, boundary=boundary)


def app_routes(app: Any) -> frozenset[str]:
    """The route templates the app itself declares: the closed set of `route` label values. The
    app's own top-level routes plus every OpenAPI path (FastAPI keeps included routers behind a
    private wrapper, so the public OpenAPI document is the reliable list of their templates)."""
    top = {
        path
        for route in app.router.routes
        if isinstance(path := getattr(route, "path_format", None), str)
    }
    return frozenset(top | set(app.openapi().get("paths", {})))


def _span_name(method: str) -> str:
    return f"http_{method.lower()}" if method in HTTP_METHODS else "http_other"


class ObservabilityMiddleware:
    """Pure ASGI middleware: one server span and one metrics observation per HTTP request."""

    def __init__(self, app: Any, observability: Observability) -> None:
        self.app = app
        self.observability = observability

    def _parent_context(self, scope: Mapping[str, Any]) -> Any:
        parsed = parse_traceparent(scope.get("headers") or ())
        if parsed is None:
            return None
        if isinstance(parsed, str):
            self.observability.metrics.traceparent_ignored(parsed)
            return None
        trace_id, span_id = parsed
        # Correlation only: the parent's ids. The client's flags are not read (the server's own
        # sampler decides) and nothing else in the request sees this context.
        remote = SpanContext(
            trace_id=int(trace_id, 16),
            span_id=int(span_id, 16),
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
        return otel_trace.set_span_in_context(NonRecordingSpan(remote))

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        method = scope.get("method", "")
        tracer = self.observability.tracer
        span = None
        if tracer is not None:
            span = tracer.start_span(
                _span_name(method), context=self._parent_context(scope), kind=SpanKind.SERVER
            )
        else:
            self._parent_context(scope)
        status = [500]

        async def send_status(message: Any) -> None:
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        error_code: str | None = None
        try:
            await self.app(scope, receive, send_status)
        except Exception:
            error_code = "unhandled_exception"
            raise
        finally:
            if error_code is None and status[0] >= 500:
                error_code = "http_5xx"
            route = getattr(scope.get("route"), "path_format", None)
            self.observability.metrics.observe_request(
                method,
                route if isinstance(route, str) else None,
                status[0],
                time.perf_counter() - started,
            )
            if span is not None:
                if error_code is not None:
                    span.set_attribute(_ERROR_CODE_ATTRIBUTE, error_code)
                    span.set_status(StatusCode.ERROR)
                span.end()
