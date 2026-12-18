"""FTF-0801-P1 -- the only data converter a Factory Temporal client or worker uses.

Temporal stores every workflow and activity argument, result and failure in its history (§12,
§70.1). This converter makes the FTF-H027 payload policy (packages/security/workflow_payload_policy)
the one way anything enters that history:

* A value crosses the boundary only as `ContentFree(schema, fields)`: a declared `PayloadSchema`
  (uuid / sha256 / count / bool / enum fields, no free text) and its values. It is encoded with
  `encode_workflow_payload` and read back with `decode_workflow_payload` against the schema the
  payload names, which must be registered here (`register_schema`). `None` is allowed (Temporal's
  own null encoding). Anything else -- a string, a dict, bytes, a dataclass -- has no converter
  and the SDK refuses it before a byte is sent.
* A failure is reduced to `sanitize_workflow_failure`'s stable code: the failure's message and
  type are that code, there is no stack trace, no cause chain and no details. The exception's
  own message, arguments and traceback never reach the history.

Disclosed (as in FTF-H027-P1): a uuid or sha256 field still carries caller-chosen bits; the capacity
is fixed and bounded.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from packages.security.workflow_payload_policy import (
    PayloadRefusedError,
    PayloadSchema,
    decode_workflow_payload,
    encode_workflow_payload,
    sanitize_workflow_failure,
)
from temporalio.api.common.v1 import Payload
from temporalio.api.failure.v1 import Failure
from temporalio.converter import (
    BinaryNullPayloadConverter,
    CompositePayloadConverter,
    DataConverter,
    DefaultFailureConverter,
    EncodingPayloadConverter,
    PayloadCodec,
    PayloadConverter,
)
from temporalio.exceptions import ApplicationError

__all__ = [
    "CONTENT_FREE_ENCODING",
    "ContentFree",
    "ContentFreeFailureConverter",
    "ContentFreePayloadConverter",
    "SovraPayloadConverter",
    "UnregisteredSchemaError",
    "data_converter",
    "register_schema",
]

CONTENT_FREE_ENCODING = "json/sovra-content-free"


class UnregisteredSchemaError(PayloadRefusedError):
    """A payload names a schema this process has not registered: refused, never guessed."""

    code = "payload_schema_unregistered"


@dataclass(frozen=True)
class ContentFree:
    """A workflow or activity value: a declared schema and its content-free field values."""

    schema: PayloadSchema
    fields: Mapping[str, object] = field(default_factory=dict)


_SCHEMAS: dict[str, PayloadSchema] = {}
_LOCK = threading.Lock()


def register_schema(schema: PayloadSchema) -> PayloadSchema:
    """Declare a schema a history may hold. A second, different schema under one name is refused
    (a name always means one field set)."""
    if type(schema) is not PayloadSchema:
        raise PayloadRefusedError("only a PayloadSchema can be registered")
    with _LOCK:
        held = _SCHEMAS.get(schema.name)
        if held is not None and held != schema:
            raise PayloadRefusedError("a schema name is already registered with other fields")
        _SCHEMAS[schema.name] = schema
    return schema


def _registered(name: object) -> PayloadSchema:
    with _LOCK:
        schema = _SCHEMAS.get(name) if type(name) is str else None
    if schema is None:
        raise UnregisteredSchemaError("payload names an unregistered schema")
    return schema


class ContentFreePayloadConverter(EncodingPayloadConverter):
    """`ContentFree` values only; every other value is not this converter's (the composite then
    has no converter for it, and the SDK refuses it)."""

    # A class attribute, not a property: the SDK reads `encoding` by name (as on its own
    # converters) and there is nothing to compute.
    encoding = CONTENT_FREE_ENCODING

    def to_payload(self, value: Any) -> Payload | None:
        if type(value) is not ContentFree:
            return None
        data = encode_workflow_payload(_registered(value.schema.name), value.fields)
        if value.schema != _registered(value.schema.name):
            raise PayloadRefusedError("the value's schema is not the registered one")
        return Payload(metadata={"encoding": CONTENT_FREE_ENCODING.encode("ascii")}, data=data)

    def from_payload(self, payload: Payload, type_hint: type | None = None) -> Any:
        try:
            name = json.loads(payload.data.decode("ascii")).get("schema")
        except (UnicodeDecodeError, ValueError, AttributeError) as exc:
            raise PayloadRefusedError("payload is not a content-free envelope") from exc
        schema = _registered(name)
        return ContentFree(schema, dict(decode_workflow_payload(schema, payload.data)))


class SovraPayloadConverter(CompositePayloadConverter):
    """Temporal's null encoding and the content-free converter, nothing else: no JSON, no bytes,
    no protobuf fallback."""

    def __init__(self) -> None:
        super().__init__(BinaryNullPayloadConverter(), ContentFreePayloadConverter())


class ContentFreeFailureConverter(DefaultFailureConverter):
    """Every failure as its stable code only. The original exception is replaced before the SDK
    serializes it, so its message, arguments, traceback and cause never reach the history."""

    def to_failure(
        self,
        exception: BaseException,
        payload_converter: PayloadConverter,
        failure: Failure,
    ) -> None:
        code = json.loads(sanitize_workflow_failure(exception, correlation_id=str(uuid.uuid4())))[
            "code"
        ]
        retryable = not bool(getattr(exception, "non_retryable", False))
        replacement = ApplicationError(code, type=code, non_retryable=not retryable)
        super().to_failure(replacement, payload_converter, failure)
        failure.ClearField("stack_trace")
        failure.ClearField("cause")
        failure.ClearField("encoded_attributes")


def data_converter(codec: PayloadCodec) -> DataConverter:
    """The one data converter for every Factory Temporal client and worker: the content-free
    converter first (a declared schema, or refused), then `codec` (`codec.AesGcmPayloadCodec`,
    FTF-H027 C10) over every payload it produced. There is no converter without a codec."""
    if not isinstance(codec, PayloadCodec):
        raise TypeError("a payload codec is required")
    return DataConverter(
        payload_converter_class=SovraPayloadConverter,
        failure_converter_class=ContentFreeFailureConverter,
        payload_codec=codec,
    )
