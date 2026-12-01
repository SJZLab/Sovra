"""FTF-H027-P2 -- metadata-only Temporal histories (RELEASE_1 §12, §65.2, §77).

§12: "Temporal stores workflow arguments/results/history; jobs pass opaque
references, not raw examples ... keep workflow IDs, task queues, search
attributes and metric labels content-free. Inspect histories ... during tests."

FTF-H027-P1 built the payload codec (`workflow_payload_policy`). This module
binds it to Temporal:

* `WorkflowContract` declares one workflow kind: its code-shaped kind, its one
  task queue, its input schema, its signal schemas and its optional memo
  schema. A workflow kind that is not declared does not exist (P1 review
  advisory 3: the `<kind>` part of a workflow id is now a declared value, not
  41 characters of free text).
* `build_start_request`, `build_signal_request` and `build_terminate_request`
  produce the JSON bodies of the Temporal frontend HTTP API. Every payload in
  them comes from `encode_workflow_payload`, and a terminate reason is
  `sanitize_workflow_failure`, never an exception message. A caller can
  therefore put only declared, content-free values into a history through
  these builders.
* `audit_history` reads a history back from Temporal (the HTTP API's JSON) and
  re-validates every event against the contract. It checks the closed event
  types, workflow type, task queue, every input/signal/memo payload under its
  declared schema, no header or search attributes, and a terminate reason that
  is a sanitized failure. It returns violation codes only and never a value.
  A history written by anything that bypassed the builders fails here.

Payloads arrive in either of the HTTP API's two JSON forms: the full proto form
(`metadata.encoding` = base64 "json/plain", base64 `data`) or the JSON
shorthand. Both are canonicalised and then decoded with
`decode_workflow_payload`.

Scope (disclosed): no Temporal SDK is in uv.lock and none is added. The
integration talks to the pinned `temporalio/auto-setup` server through its
HTTP API, so no Factory workflow or worker runs yet. Payloads are not
encrypted at rest by a payload codec. §12 asks for that, and this module only
guarantees that what is stored is content-free metadata. There is no DLQ,
Temporal UI or Temporal backup in the stack to inspect. UNWIRED: no product service builds these
requests yet.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from packages.security.workflow_payload_policy import (
    PayloadSchema,
    WorkflowPayloadError,
    decode_workflow_payload,
    encode_workflow_payload,
    sanitize_workflow_failure,
)

__all__ = [
    "ALLOWED_EVENT_TYPES",
    "TemporalHistoryError",
    "InvalidWorkflowContractError",
    "InvalidHistoryRequestError",
    "WorkflowContract",
    "HistoryAudit",
    "declared_workflow_id",
    "build_start_request",
    "build_signal_request",
    "build_terminate_request",
    "audit_history",
]

ALLOWED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
        "EVENT_TYPE_WORKFLOW_TASK_SCHEDULED",
        "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED",
        "EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED",
    }
)
_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,40}")
_QUEUE_RE = re.compile(r"[a-z][a-z0-9-]{0,62}")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_JSON_PLAIN_B64 = base64.b64encode(b"json/plain").decode("ascii")
_IDENTITY = "sovra-boundary"
_IDENTITIES = frozenset({_IDENTITY})
_MAX_SIGNALS = 16
_DURATION_RE = re.compile(r"[0-9]{1,7}(\.[0-9]{1,9})?s")
# Closed key sets, from the events the real 1.24 HTTP API returns (CI, FTF-H027-P2).
# Any other key -- lastCompletionResult, continuedFailure, cronSchedule,
# parentWorkflowExecution, userMetadata, links ... -- is a violation, never ignored.
_EVENT_KEYS = frozenset({"eventId", "eventTime", "eventType", "taskId"})
_ATTRIBUTES_KEY = MappingProxyType(
    {
        "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED": "workflowExecutionStartedEventAttributes",
        "EVENT_TYPE_WORKFLOW_TASK_SCHEDULED": "workflowTaskScheduledEventAttributes",
        "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED": "workflowExecutionSignaledEventAttributes",
        "EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED": "workflowExecutionTerminatedEventAttributes",
    }
)
_ATTRIBUTE_KEYS = MappingProxyType(
    {
        "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED": frozenset(
            {
                "attempt",
                "firstExecutionRunId",
                "firstWorkflowTaskBackoff",
                "identity",
                "input",
                "memo",
                "originalExecutionRunId",
                "taskQueue",
                "workflowId",
                "workflowTaskTimeout",
                "workflowType",
                "header",
                "searchAttributes",
            }
        ),
        "EVENT_TYPE_WORKFLOW_TASK_SCHEDULED": frozenset(
            {"attempt", "startToCloseTimeout", "taskQueue"}
        ),
        "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED": frozenset(
            {"identity", "input", "signalName", "header"}
        ),
        "EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED": frozenset({"identity", "reason", "details"}),
    }
)
_MAX_EVENTS = 10_000


class TemporalHistoryError(Exception):
    """Base. Every subclass carries a stable `code`, and messages never echo a value."""

    code = "temporal_history_error"


class InvalidWorkflowContractError(TemporalHistoryError):
    code = "workflow_contract_invalid"


class InvalidHistoryRequestError(TemporalHistoryError):
    code = "workflow_history_request_invalid"


@dataclass(frozen=True)
class WorkflowContract:
    kind: str
    task_queue: str
    input_schema: PayloadSchema
    signal_schemas: Mapping[str, PayloadSchema]
    memo_schema: PayloadSchema | None = None

    def __post_init__(self) -> None:
        if type(self.kind) is not str or not _CODE_RE.fullmatch(self.kind):
            raise InvalidWorkflowContractError("kind must be a code")
        if type(self.task_queue) is not str or not _QUEUE_RE.fullmatch(self.task_queue):
            raise InvalidWorkflowContractError("task queue must be a declared queue name")
        if type(self.input_schema) is not PayloadSchema:
            raise InvalidWorkflowContractError("input schema must be a PayloadSchema")
        if self.memo_schema is not None and type(self.memo_schema) is not PayloadSchema:
            raise InvalidWorkflowContractError("memo schema must be a PayloadSchema")
        if not isinstance(self.signal_schemas, Mapping) or len(self.signal_schemas) > _MAX_SIGNALS:
            raise InvalidWorkflowContractError("signal schemas must be a small mapping")
        frozen: dict[str, PayloadSchema] = {}
        for name, schema in self.signal_schemas.items():
            if type(name) is not str or not _CODE_RE.fullmatch(name):
                raise InvalidWorkflowContractError("signal names must be codes")
            if type(schema) is not PayloadSchema:
                raise InvalidWorkflowContractError("signal schemas must be PayloadSchemas")
            frozen[name] = schema
        object.__setattr__(self, "signal_schemas", MappingProxyType(frozen))


@dataclass(frozen=True)
class HistoryAudit:
    workflow_id: str
    event_count: int
    payload_count: int
    violations: tuple[str, ...]

    @property
    def content_free(self) -> bool:
        return not self.violations


def _contract(value: object) -> WorkflowContract:
    if type(value) is not WorkflowContract:
        raise InvalidWorkflowContractError("contract must be a WorkflowContract")
    return value


def declared_workflow_id(contract: WorkflowContract, run_uuid: str) -> str:
    """`<declared kind>-<uuid>`, checked by the P1 identity rule."""
    checked = _contract(contract)
    if type(run_uuid) is not str or not _UUID_RE.fullmatch(run_uuid):
        raise InvalidHistoryRequestError("run id must be a canonical uuid")
    # kind is a contract-validated code and run_uuid a canonical uuid: this is exactly
    # the P1 `<kind>-<uuid>` identity, with the kind drawn from a declared contract.
    return f"{checked.kind}-{run_uuid}"


def _owned_workflow_id(contract: WorkflowContract, workflow_id: object) -> str:
    if type(workflow_id) is not str or not workflow_id.startswith(contract.kind + "-"):
        raise InvalidHistoryRequestError("workflow id does not belong to this contract")
    return declared_workflow_id(contract, workflow_id[len(contract.kind) + 1 :])


def _payload(schema: PayloadSchema, fields: Mapping[str, object]) -> dict[str, object]:
    data = encode_workflow_payload(schema, fields)
    return {"metadata": {"encoding": _JSON_PLAIN_B64}, "data": base64.b64encode(data).decode()}


def build_start_request(
    contract: WorkflowContract,
    workflow_id: str,
    request_id: str,
    fields: Mapping[str, object],
    memo_fields: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """StartWorkflowExecution body for the frontend HTTP API."""
    checked = _contract(contract)
    owned = _owned_workflow_id(checked, workflow_id)
    if type(request_id) is not str or not _UUID_RE.fullmatch(request_id):
        raise InvalidHistoryRequestError("request id must be a canonical uuid")
    body: dict[str, object] = {
        "workflowId": owned,
        "workflowType": {"name": checked.kind},
        "taskQueue": {"name": checked.task_queue},
        "input": {"payloads": [_payload(checked.input_schema, fields)]},
        "identity": _IDENTITY,
        "requestId": request_id,
    }
    if memo_fields is not None:
        if checked.memo_schema is None:
            raise InvalidHistoryRequestError("this contract declares no memo")
        body["memo"] = {"fields": {"meta": _payload(checked.memo_schema, memo_fields)}}
    return body


def build_signal_request(
    contract: WorkflowContract,
    workflow_id: str,
    signal_name: str,
    fields: Mapping[str, object],
) -> dict[str, object]:
    checked = _contract(contract)
    owned = _owned_workflow_id(checked, workflow_id)
    if type(signal_name) is not str or signal_name not in checked.signal_schemas:
        raise InvalidHistoryRequestError("signal is not declared by this contract")
    return {
        "workflowExecution": {"workflowId": owned},
        "signalName": signal_name,
        "input": {"payloads": [_payload(checked.signal_schemas[signal_name], fields)]},
        "identity": _IDENTITY,
    }


def build_terminate_request(error: BaseException, *, correlation_id: str) -> dict[str, object]:
    """The terminate reason is the sanitized failure, never the exception text."""
    reason = sanitize_workflow_failure(error, correlation_id=correlation_id).decode("ascii")
    return {"reason": reason, "identity": _IDENTITY}


# -- audit -------------------------------------------------------------------


def _payload_bytes(raw: object) -> bytes | None:
    """Canonical JSON bytes of one payload in either HTTP JSON form, or None."""
    if type(raw) is dict and "metadata" in raw:
        metadata = raw.get("metadata")
        if type(metadata) is not dict or set(raw) - {"metadata", "data"}:
            return None
        if metadata != {"encoding": _JSON_PLAIN_B64}:
            return None
        try:
            value = json.loads(base64.b64decode(str(raw.get("data", "")), validate=True))
        except (binascii.Error, ValueError):
            return None
    else:
        value = raw
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("ascii")
    except (TypeError, ValueError):
        return None


def _decodes(schema: PayloadSchema, raw: object) -> bool:
    data = _payload_bytes(raw)
    try:  # decode refuses None (not bytes) like any other malformed payload
        decode_workflow_payload(schema, data)  # type: ignore[arg-type]
    except WorkflowPayloadError:
        return False
    return True


def _single_payload(container: object) -> object | None:
    """The one payload of a `Payloads` value: `{"payloads": [x]}`, or the bare list
    `[x]` the 1.24 HTTP API returns when it renders payloads in shorthand."""
    payloads = container
    if type(container) is dict:
        if set(container) != {"payloads"}:
            return None
        payloads = container["payloads"]
    if type(payloads) is not list or len(payloads) != 1:
        return None
    return payloads[0]


def _queue_forms(task_queue: str) -> tuple[dict[str, str], ...]:
    """The declared queue as sent, or as the server echoes it (a normal queue only:
    a sticky or other kind is not the declared queue)."""
    return ({"name": task_queue}, {"name": task_queue, "kind": "TASK_QUEUE_KIND_NORMAL"})


def _shape_ok(attrs: dict) -> bool:
    """The free-form scalar fields the server writes itself must have their own shapes."""
    for key in ("firstExecutionRunId", "originalExecutionRunId"):
        value = attrs.get(key, "00000000-0000-4000-8000-000000000000")
        if type(value) is not str or not _UUID_RE.fullmatch(value):
            return False
    for key in ("firstWorkflowTaskBackoff", "workflowTaskTimeout", "startToCloseTimeout"):
        value = attrs.get(key, "0s")
        if type(value) is not str or not _DURATION_RE.fullmatch(value):
            return False
    attempt = attrs.get("attempt", 1)
    return type(attempt) is int and 1 <= attempt <= 1000


def _audit_started(contract: WorkflowContract, owned: str, attrs: dict, out: list[str]) -> int:
    expected_type = {"name": contract.kind}
    if attrs.get("workflowType") != expected_type:
        out.append("workflow_type_undeclared")
    if attrs.get("workflowId", owned) not in (owned,):
        out.append("workflow_id_unexpected")
    if attrs.get("taskQueue") not in _queue_forms(contract.task_queue):
        out.append("task_queue_undeclared")
    if attrs.get("identity", _IDENTITY) not in _IDENTITIES:
        out.append("identity_unexpected")
    for key in ("header", "searchAttributes"):
        if attrs.get(key) not in (None, {}, {"fields": {}}, {"indexedFields": {}}):
            out.append(f"{key.lower()}_present")
    count = 0
    single = _single_payload(attrs.get("input"))
    if single is None or not _decodes(contract.input_schema, single):
        out.append("input_payload_not_declared")
    count += 1
    memo = attrs.get("memo")
    if memo not in (None, {}, {"fields": {}}):
        fields = memo.get("fields") if type(memo) is dict else None
        if (
            contract.memo_schema is None
            or type(fields) is not dict
            or set(fields) != {"meta"}
            or not _decodes(contract.memo_schema, fields["meta"])
        ):
            out.append("memo_not_declared")
        count += 1
    return count


def _audit_signaled(contract: WorkflowContract, attrs: dict, out: list[str]) -> int:
    name = attrs.get("signalName")
    schema = contract.signal_schemas.get(name) if type(name) is str else None
    single = _single_payload(attrs.get("input"))
    if schema is None or single is None or not _decodes(schema, single):
        out.append("signal_payload_not_declared")
    if attrs.get("identity", _IDENTITY) not in _IDENTITIES:
        out.append("identity_unexpected")
    if attrs.get("header") not in (None, {}, {"fields": {}}):
        out.append("header_present")
    return 1


def _audit_terminated(attrs: dict, out: list[str]) -> int:
    if attrs.get("identity", _IDENTITY) not in _IDENTITIES:
        out.append("identity_unexpected")
    reason = attrs.get("reason")
    ok = False
    if type(reason) is str:
        try:
            doc = json.loads(reason)
        except ValueError:
            doc = None
        ok = (
            type(doc) is dict
            and set(doc) == {"code", "correlation_id"}
            and type(doc["code"]) is str
            and _CODE_RE.fullmatch(doc["code"]) is not None
            and type(doc["correlation_id"]) is str
            and _UUID_RE.fullmatch(doc["correlation_id"]) is not None
            and json.dumps(doc, sort_keys=True, separators=(",", ":")) == reason
        )
    if not ok:
        out.append("terminate_reason_not_sanitized")
    if attrs.get("details") not in (None, {}, {"payloads": []}):
        out.append("terminate_details_present")
    return 0


def audit_history(contract: WorkflowContract, workflow_id: str, history: object) -> HistoryAudit:
    """Re-validate one workflow history (the HTTP API's GetWorkflowExecutionHistory
    JSON) against its declared contract. Violation codes only, never values."""
    checked = _contract(contract)
    owned = _owned_workflow_id(checked, workflow_id)
    violations: list[str] = []
    events = (history.get("history") or {}).get("events") if type(history) is dict else None
    if type(events) is not list or not events or len(events) > _MAX_EVENTS:
        return HistoryAudit(owned, 0, 0, ("history_unreadable",))
    # A further page the caller never fetched may hold anything: unproven, not clean.
    if cast(dict, history).get("nextPageToken") not in (None, ""):
        violations.append("history_incomplete")
    payloads = 0
    started = 0
    expected_queues = _queue_forms(checked.task_queue)
    for event in events:
        if type(event) is not dict:
            violations.append("event_malformed")
            continue
        kind = event.get("eventType")
        if kind not in ALLOWED_EVENT_TYPES:
            violations.append("event_type_unexpected")
            continue
        attrs_key = _ATTRIBUTES_KEY[kind]
        attrs = event.get(attrs_key)
        if not set(event) <= _EVENT_KEYS | {attrs_key} or type(attrs) is not dict:
            violations.append("event_malformed")
            continue
        if not set(attrs) <= _ATTRIBUTE_KEYS[kind]:
            violations.append("event_attribute_unexpected")
        if not _shape_ok(attrs):
            violations.append("event_attribute_malformed")
        if kind == "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED":
            started += 1
            payloads += _audit_started(checked, owned, attrs, violations)
        elif kind == "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED":
            payloads += _audit_signaled(checked, attrs, violations)
        elif kind == "EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED":
            payloads += _audit_terminated(attrs, violations)
        elif attrs.get("taskQueue") not in expected_queues:
            violations.append("task_queue_undeclared")
    first = events[0]
    if type(first) is not dict or first.get("eventType") != "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED":
        violations.append("history_does_not_start")
    if started > 1:
        violations.append("history_started_twice")
    return HistoryAudit(owned, len(events), payloads, tuple(sorted(set(violations))))
