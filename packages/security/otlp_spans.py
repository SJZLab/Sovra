"""FTF-0006-F1 -- the OTLP/HTTP trace body, built from content-free fields only (§11-12, §65.4).

The private boundary's `telemetry` surface accepts only FTF-0903 events, never a raw body
(packages/security/privacy_boundary.py). An OpenTelemetry span as the SDK records it carries a
resource (host name, process, command line), attributes, events and links that any code may set,
so it is never serialized as it is. `encode_spans` writes an OTLP `ExportTraceServiceRequest` from
`ExportSpan` values instead, and each of those is first checked as an FTF-0903 `span` event
(`emit_event("span", ...)`): the span id, parent span id, name (a short code), duration, status and
error code, each of a bounded shape. The only other fields are the trace id and the two
timestamps, checked here (32 and 16 lower-case hex digits, never all zero; integer nanoseconds).
The resource holds `service.name` from a closed set and nothing else.

Pure: no socket. Errors carry a stable `code` and a constant message that never echoes a value.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from packages.security.content_free_telemetry import ContentFreeTelemetryError, emit_event

__all__ = [
    "MAX_SPANS_PER_EXPORT",
    "SERVICE_NAMES",
    "SPAN_KINDS",
    "ExportSpan",
    "InvalidExportSpanError",
    "encode_spans",
]

# The services that export traces (closed): the API today.
SERVICE_NAMES: tuple[str, ...] = ("sovra-api",)
SPAN_KINDS: tuple[str, ...] = ("server", "internal")
MAX_SPANS_PER_EXPORT = 512
_TRACE_ID_RE = re.compile(r"[0-9a-f]{32}")
_SPAN_ID_RE = re.compile(r"[0-9a-f]{16}")
_MAX_NANOS = 2**63 - 1
_SCOPE_NAME = "sovra"


class InvalidExportSpanError(ValueError):
    """A span, or the batch, is outside the closed shape. Nothing is encoded."""

    code = "otlp_span_invalid"

    def __init__(self) -> None:
        super().__init__("a span is outside the content-free export shape")


@dataclass(frozen=True)
class ExportSpan:
    """One finished span, as the fields the export may carry."""

    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    start_unix_nano: int
    end_unix_nano: int
    status: str
    error_code: str | None = None


def _hex_id(value: object, pattern: re.Pattern[str]) -> bytes:
    if type(value) is not str or not pattern.fullmatch(value):
        raise InvalidExportSpanError()
    raw = bytes.fromhex(value)
    if not any(raw):
        raise InvalidExportSpanError()
    return raw


def _nanos(value: object) -> int:
    if type(value) is not int or not 0 < value <= _MAX_NANOS:
        raise InvalidExportSpanError()
    return value


def _checked(span: object) -> tuple[ExportSpan, bytes, bytes, bytes]:
    if type(span) is not ExportSpan:
        raise InvalidExportSpanError()
    trace_id = _hex_id(span.trace_id, _TRACE_ID_RE)
    span_id = _hex_id(span.span_id, _SPAN_ID_RE)
    parent = b"" if span.parent_span_id is None else _hex_id(span.parent_span_id, _SPAN_ID_RE)
    start, end = _nanos(span.start_unix_nano), _nanos(span.end_unix_nano)
    if end < start or type(span.kind) is not str or span.kind not in SPAN_KINDS:
        raise InvalidExportSpanError()
    fields: dict[str, object] = {
        "span_id": span.span_id,
        "name": span.name,
        "duration_ms": (end - start) / 1_000_000,
        "status": span.status,
    }
    if span.parent_span_id is not None:
        fields["parent_span_id"] = span.parent_span_id
    if span.error_code is not None:
        fields["error_code"] = span.error_code
    try:
        # FTF-0903 is the content rule: every named field must pass its own bounded shape.
        emit_event("span", fields)
    except ContentFreeTelemetryError:
        raise InvalidExportSpanError() from None
    return span, trace_id, span_id, parent


def encode_spans(service: str, spans: Sequence[ExportSpan]) -> bytes:
    """The OTLP/HTTP protobuf body for `spans` (1 to MAX_SPANS_PER_EXPORT), or
    `InvalidExportSpanError` when the service or any span is outside the closed shape."""
    if type(service) is not str or service not in SERVICE_NAMES:
        raise InvalidExportSpanError()
    if not isinstance(spans, Sequence) or not 0 < len(spans) <= MAX_SPANS_PER_EXPORT:
        raise InvalidExportSpanError()
    checked = [_checked(span) for span in spans]
    # Imported here so a process that never exports traces does not load protobuf.
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )
    from opentelemetry.proto.common.v1.common_pb2 import (
        AnyValue,
        InstrumentationScope,
        KeyValue,
    )
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource
    from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span, Status

    kinds = {"server": Span.SPAN_KIND_SERVER, "internal": Span.SPAN_KIND_INTERNAL}
    statuses = {"ok": Status.STATUS_CODE_OK, "error": Status.STATUS_CODE_ERROR}
    encoded = []
    for span, trace_id, span_id, parent in checked:
        attributes = []
        if span.error_code is not None:
            attributes.append(
                KeyValue(key="error.type", value=AnyValue(string_value=span.error_code))
            )
        encoded.append(
            Span(
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent,
                name=span.name,
                kind=kinds[span.kind],
                start_time_unix_nano=span.start_unix_nano,
                end_time_unix_nano=span.end_unix_nano,
                attributes=attributes,
                status=Status(code=statuses[span.status]),
            )
        )
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(
                    attributes=[KeyValue(key="service.name", value=AnyValue(string_value=service))]
                ),
                scope_spans=[
                    ScopeSpans(scope=InstrumentationScope(name=_SCOPE_NAME), spans=encoded)
                ],
            )
        ]
    )
    return request.SerializeToString()
