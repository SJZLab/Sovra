#!/usr/bin/env python3
"""FTF-H027-P2 -- metadata-only Temporal history contracts, builders and audit (no DB).

Criterion ids:
  FTF-H027-P2-K  workflow contracts and declared workflow ids
  FTF-H027-P2-R  HTTP API request builders carry only codec payloads
  FTF-H027-P2-A  history audit over synthetic histories in both HTTP JSON payload forms
  FTF-H027-P2-FAULT  each guard mutated in the real module turns this suite RED

The real Temporal server proof is tests/integration/test_ftf_h027_p2_temporal_history.py.
Run: uv run python3 tests/tasks/test_ftf_h027_p2.py
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.canary_secret_generator import generate_canary  # noqa: E402
from packages.security.temporal_history_policy import (  # noqa: E402
    InvalidHistoryRequestError,
    InvalidWorkflowContractError,
    WorkflowContract,
    audit_history,
    build_signal_request,
    build_start_request,
    build_terminate_request,
    declared_workflow_id,
)
from packages.security.workflow_payload_policy import (  # noqa: E402
    InvalidWorkflowIdentityError,
    PayloadField,
    PayloadRefusedError,
    PayloadSchema,
)

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _raises(exc: type[BaseException], fn: Any, *args: Any, **kwargs: Any) -> bool:
    try:
        fn(*args, **kwargs)
    except exc:
        return True
    except Exception:  # noqa: BLE001
        return False
    return False


INPUT = PayloadSchema(
    "dataset_import",
    {
        "dataset_id": PayloadField("uuid"),
        "source_sha256": PayloadField("sha256"),
        "rows": PayloadField("count"),
    },
)
SIGNAL = PayloadSchema("progress", {"state": PayloadField("enum", values=("running", "done"))})
MEMO = PayloadSchema("memo", {"project_id": PayloadField("uuid")})
CONTRACT = WorkflowContract("dataset_import", "data-prep", INPUT, {"progress": SIGNAL}, MEMO)
RUN = "6f1c2a3b-4d5e-4f60-8a71-92b3c4d5e6f7"
REQ = "0a1b2c3d-4e5f-4061-8273-9485a6b7c8d9"
CID = "11111111-2222-4333-8444-555555555555"
WID = f"dataset_import-{RUN}"
GOOD = {"dataset_id": RUN, "source_sha256": "b" * 64, "rows": 12}
JSON_PLAIN = base64.b64encode(b"json/plain").decode()


class _Coded(Exception):
    code = "dataset_quality_not_clear"


def _history(*, shorthand: bool = False, server: bool = False) -> dict:
    """`server=True`: exactly the shape the real 1.24 HTTP API returned in CI (a bare
    payload list and a task queue echoed with its kind)."""
    start = build_start_request(CONTRACT, WID, REQ, GOOD, {"project_id": RUN})
    signal = build_signal_request(CONTRACT, WID, "progress", {"state": "running"})
    term = build_terminate_request(_Coded("boom"), correlation_id=CID)

    queue: dict = (
        {"kind": "TASK_QUEUE_KIND_NORMAL", "name": "data-prep"} if server else {"name": "data-prep"}
    )

    def form(container: dict) -> Any:
        if server:
            return [json.loads(base64.b64decode(p["data"])) for p in container["payloads"]]
        if not shorthand:
            return container
        return {
            "payloads": [json.loads(base64.b64decode(p["data"])) for p in container["payloads"]]
        }

    memo = start["memo"]["fields"]["meta"]  # type: ignore[index]
    doc = _history_doc(start, signal, term, queue, form, memo, shorthand or server)
    if server:
        events = doc["history"]["events"]
        for i, ev in enumerate(events):
            ev["eventTime"] = "2026-12-01T18:45:07.522613103Z"
            ev["taskId"] = str(1048576 + i)
        events[0]["workflowExecutionStartedEventAttributes"].update(
            firstExecutionRunId=RUN,
            originalExecutionRunId=RUN,
            workflowId=WID,
            firstWorkflowTaskBackoff="0s",
            workflowTaskTimeout="10s",
        )
        events[1]["workflowTaskScheduledEventAttributes"].update(
            attempt=1, startToCloseTimeout="10s"
        )
    return doc


def _history_doc(
    start: Any, signal: Any, term: Any, queue: Any, form: Any, memo: Any, decoded_memo: bool
) -> dict:
    return {
        "history": {
            "events": [
                {
                    "eventId": "1",
                    "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
                    "workflowExecutionStartedEventAttributes": {
                        "workflowType": {"name": "dataset_import"},
                        "taskQueue": queue,
                        "input": form(start["input"]),  # type: ignore[arg-type]
                        "memo": {
                            "fields": {
                                "meta": json.loads(base64.b64decode(memo["data"]))
                                if decoded_memo
                                else memo
                            }
                        },
                        "identity": "sovra-boundary",
                        "attempt": 1,
                    },
                },
                {
                    "eventId": "2",
                    "eventType": "EVENT_TYPE_WORKFLOW_TASK_SCHEDULED",
                    "workflowTaskScheduledEventAttributes": {"taskQueue": queue},
                },
                {
                    "eventId": "3",
                    "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED",
                    "workflowExecutionSignaledEventAttributes": {
                        "signalName": "progress",
                        "input": form(signal["input"]),  # type: ignore[arg-type]
                        "identity": "sovra-boundary",
                    },
                },
                {
                    "eventId": "4",
                    "eventType": "EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED",
                    "workflowExecutionTerminatedEventAttributes": {
                        "reason": term["reason"],
                        "identity": "sovra-boundary",
                    },
                },
            ]
        }
    }


def _attrs(h: dict, i: int) -> dict:
    ev = h["history"]["events"][i]
    return ev[next(k for k in ev if k.endswith("EventAttributes"))]


def test_contract() -> None:
    check(
        "FTF-H027-P2-K",
        "declared workflow id is <kind>-<uuid>",
        declared_workflow_id(CONTRACT, RUN) == WID,
    )
    for run, why in (
        (RUN.upper(), "uppercase uuid"),
        (RUN + "\n", "newline"),
        ("x", "not uuid"),
        (5, "non-string"),
    ):
        check(
            "FTF-H027-P2-K",
            f"run id refused: {why}",
            _raises(InvalidHistoryRequestError, declared_workflow_id, CONTRACT, run),
        )
    check(
        "FTF-H027-P2-K",
        "non-contract refused",
        _raises(InvalidWorkflowContractError, declared_workflow_id, object(), RUN),
    )
    for args, why in (
        (("Dataset", "data-prep", INPUT, {}), "uppercase kind"),
        (
            ("canary_do_not_use_patient_john_doe_and_more_x", "data-prep", INPUT, {}),
            "kind over 41 characters",
        ),
        ((5, "data-prep", INPUT, {}), "non-string kind"),
        (("k", "Data Prep", INPUT, {}), "malformed queue"),
        (("k", 5, INPUT, {}), "non-string queue"),
        (("k", "q", "schema", {}), "input schema not a PayloadSchema"),
        (("k", "q", INPUT, {"Progress": SIGNAL}), "signal name not a code"),
        (("k", "q", INPUT, {5: SIGNAL}), "signal name non-string"),
        (("k", "q", INPUT, {"s": "x"}), "signal schema wrong type"),
        (("k", "q", INPUT, [("s", SIGNAL)]), "signals not a mapping"),
        (("k", "q", INPUT, {f"s{i}": SIGNAL for i in range(17)}), "17 signals"),
        (("k", "q", INPUT, {}, "memo"), "memo schema wrong type"),
    ):
        check(
            "FTF-H027-P2-K",
            f"contract refused: {why}",
            _raises(InvalidWorkflowContractError, WorkflowContract, *args),
        )
    check(
        "FTF-H027-P2-K",
        "41-char kind, 16 signals and no memo are accepted",
        not _raises(
            Exception, WorkflowContract, "a" * 41, "q", INPUT, {f"s{i}": SIGNAL for i in range(16)}
        ),
    )
    sig = {"progress": SIGNAL}
    c = WorkflowContract("k", "q", INPUT, sig)
    sig["extra"] = SIGNAL
    check(
        "FTF-H027-P2-K",
        "signal schemas frozen at construction",
        set(c.signal_schemas) == {"progress"},
    )


def test_builders() -> None:
    body = build_start_request(CONTRACT, WID, REQ, GOOD, {"project_id": RUN})
    payload = body["input"]["payloads"][0]  # type: ignore[index]
    check(
        "FTF-H027-P2-R",
        "start carries declared type, queue, identity and request id",
        body["workflowId"] == WID
        and body["workflowType"] == {"name": "dataset_import"}
        and body["taskQueue"] == {"name": "data-prep"}
        and body["identity"] == "sovra-boundary"
        and body["requestId"] == REQ,
    )
    check(
        "FTF-H027-P2-R",
        "input payload is the canonical codec bytes, json/plain",
        payload["metadata"] == {"encoding": JSON_PLAIN}
        and base64.b64decode(payload["data"]).startswith(b'{"fields":{"dataset_id":'),
    )
    check(
        "FTF-H027-P2-R",
        "no memo key without memo fields",
        "memo" not in build_start_request(CONTRACT, WID, REQ, GOOD),
    )
    marker = generate_canary()
    check(
        "FTF-H027-P2-R",
        "content in an input field is refused by the codec",
        _raises(
            PayloadRefusedError,
            build_start_request,
            CONTRACT,
            WID,
            REQ,
            {**GOOD, "dataset_id": marker.value},
        ),
    )
    check(
        "FTF-H027-P2-R",
        "an undeclared input field (raw example) is refused",
        _raises(
            PayloadRefusedError, build_start_request, CONTRACT, WID, REQ, {**GOOD, "example": "x"}
        ),
    )
    check(
        "FTF-H027-P2-R",
        "memo on a contract without memo is refused",
        _raises(
            InvalidHistoryRequestError,
            build_start_request,
            WorkflowContract("dataset_import", "data-prep", INPUT, {}),
            WID,
            REQ,
            GOOD,
            {},
        ),
    )
    for wid, why in (
        (f"other-{RUN}", "another kind"),
        (f"datasetximport-{RUN}", "same-length other kind"),
        (f"dataset_import-{RUN}x", "bad uuid"),
        (f"{marker.value}-{RUN}", "canary kind"),
        (5, "non-string"),
    ):
        check(
            "FTF-H027-P2-R",
            f"workflow id refused: {why}",
            _raises(InvalidHistoryRequestError, build_start_request, CONTRACT, wid, REQ, GOOD),
        )
    check(
        "FTF-H027-P2-R",
        "request id must be a uuid",
        _raises(InvalidHistoryRequestError, build_start_request, CONTRACT, WID, "r", GOOD),
    )
    sig = build_signal_request(CONTRACT, WID, "progress", {"state": "done"})
    check(
        "FTF-H027-P2-R",
        "signal carries declared name and codec payload",
        sig["signalName"] == "progress"
        and sig["workflowExecution"] == {"workflowId": WID}
        and sig["identity"] == "sovra-boundary"
        and base64.b64decode(sig["input"]["payloads"][0]["data"])  # type: ignore[index]
        == b'{"fields":{"state":"done"},"schema":"progress","v":1}',
    )
    for name in ("other", "PROGRESS", 5):
        check(
            "FTF-H027-P2-R",
            f"undeclared signal refused: {name!r}",
            _raises(
                InvalidHistoryRequestError,
                build_signal_request,
                CONTRACT,
                WID,
                name,
                {"state": "done"},
            ),
        )
    term = build_terminate_request(_Coded(f"row had {marker.value}"), correlation_id=CID)
    check(
        "FTF-H027-P2-R",
        "terminate reason is the sanitized failure only",
        term
        == {
            "reason": f'{{"code":"dataset_quality_not_clear","correlation_id":"{CID}"}}',
            "identity": "sovra-boundary",
        },
    )
    check(
        "FTF-H027-P2-R",
        "terminate with a bad correlation id is refused",
        _raises(
            InvalidWorkflowIdentityError, build_terminate_request, _Coded(), correlation_id="x"
        ),
    )


def test_audit() -> None:
    real = _history(server=True)
    check(
        "FTF-H027-P2-A",
        "the real server event carries every observed key",
        set(_attrs(real, 0)) >= {"firstExecutionRunId", "workflowId", "workflowTaskTimeout"}
        and "taskId" in real["history"]["events"][0],
    )
    for shorthand, server, form in (
        (False, False, "proto"),
        (True, False, "shorthand"),
        (False, True, "real 1.24 server shape"),
    ):
        audit = audit_history(CONTRACT, WID, _history(shorthand=shorthand, server=server))
        check(
            "FTF-H027-P2-A",
            f"a builder-made history is content-free ({form})",
            audit.content_free
            and audit.violations == ()
            and audit.event_count == 4
            and audit.payload_count == 3
            and audit.workflow_id == WID,
        )
    marker = generate_canary()

    def bad(why: str, code: str, mutate: Any, history: dict | None = None) -> None:
        h = copy.deepcopy(history or _history())
        mutate(h)
        audit = audit_history(CONTRACT, WID, h)
        check(
            "FTF-H027-P2-A",
            f"violation {code}: {why}",
            code in audit.violations and not audit.content_free,
        )
        check(
            "FTF-H027-P2-A", f"violations never echo values: {why}", marker.value not in repr(audit)
        )

    raw = {
        "payloads": [
            {
                "metadata": {"encoding": JSON_PLAIN},
                "data": base64.b64encode(json.dumps({"example": marker.value}).encode()).decode(),
            }
        ]
    }
    bad(
        "raw example as input",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0).__setitem__("input", raw),
    )
    bad(
        "raw shorthand input",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0).__setitem__("input", {"payloads": [marker.value]}),
    )
    bad(
        "two input payloads",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"]["payloads"].append(_attrs(h, 0)["input"]["payloads"][0]),
    )
    bad("input missing", "input_payload_not_declared", lambda h: _attrs(h, 0).pop("input"))
    bad(
        "input with an extra key",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"].__setitem__("x", 1),
    )
    bad(
        "binary encoding",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"]["payloads"][0]["metadata"].__setitem__(
            "encoding", base64.b64encode(b"binary/plain").decode()
        ),
    )
    bad(
        "payload with extra key",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"]["payloads"][0].__setitem__("x", 1),
    )
    bad(
        "metadata not a dict",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"]["payloads"][0].__setitem__("metadata", "json/plain"),
    )
    bad(
        "data not base64",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"]["payloads"][0].__setitem__("data", "!!"),
    )
    bad(
        "data base64 of non-JSON",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"]["payloads"][0].__setitem__(
            "data", base64.b64encode(b"{").decode()
        ),
    )
    bad(
        "shorthand NaN",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0).__setitem__("input", {"payloads": [float("nan")]}),
    )
    bad(
        "shorthand non-JSON object",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0).__setitem__("input", {"payloads": [{1, 2}]}),
    )
    srv = _history(server=True)
    for key, value in (
        ("lastCompletionResult", {"payloads": [{"x": marker.value}]}),
        ("continuedFailure", {"message": marker.value}),
        ("cronSchedule", marker.value),
        ("parentWorkflowExecution", {"workflowId": marker.value}),
        ("prevAutoResetPoints", {"points": []}),
        ("anythingElse", 1),
    ):
        bad(
            f"started event carries {key}",
            "event_attribute_unexpected",
            lambda h, k=key, v=value: _attrs(h, 0).__setitem__(k, v),
            srv,
        )
    for i, name in ((1, "scheduled"), (2, "signalled"), (3, "terminated")):
        bad(
            f"{name} event carries an extra attribute",
            "event_attribute_unexpected",
            lambda h, i=i: _attrs(h, i).__setitem__("extra", marker.value),
            srv,
        )
    for key in ("userMetadata", "links", "workerMayIgnore"):
        bad(
            f"event-level {key}",
            "event_malformed",
            lambda h, k=key: h["history"]["events"][0].__setitem__(k, {"summary": marker.value}),
            srv,
        )
    bad(
        "attributes key does not match the event type",
        "event_malformed",
        lambda h: h["history"]["events"][2].__setitem__(
            "activityTaskScheduledEventAttributes",
            h["history"]["events"][2].pop("workflowExecutionSignaledEventAttributes"),
        ),
        srv,
    )
    bad(
        "a further page was never read",
        "history_incomplete",
        lambda h: h.__setitem__("nextPageToken", "CAESAA=="),
        srv,
    )
    h_last = _history(server=True)
    h_last["nextPageToken"] = ""
    check(
        "FTF-H027-P2-A",
        "an empty nextPageToken is the last page",
        audit_history(CONTRACT, WID, h_last).content_free,
    )
    bad(
        "terminate identity carries content",
        "identity_unexpected",
        lambda h: _attrs(h, 3).__setitem__("identity", marker.value),
        srv,
    )
    bad(
        "started workflowId is another workflow",
        "workflow_id_unexpected",
        lambda h: _attrs(h, 0).__setitem__("workflowId", f"dataset_import-{CID}"),
        srv,
    )
    bad(
        "started workflowId carries content",
        "workflow_id_unexpected",
        lambda h: _attrs(h, 0).__setitem__("workflowId", marker.value),
        srv,
    )
    for key, value, why in (
        ("firstExecutionRunId", marker.value, "run id with content"),
        ("originalExecutionRunId", 5, "run id non-string"),
        ("firstWorkflowTaskBackoff", marker.value, "backoff with content"),
        ("workflowTaskTimeout", "10 s", "timeout malformed"),
        ("attempt", 0, "attempt 0"),
        ("attempt", 1001, "attempt 1001"),
        ("attempt", True, "attempt bool"),
    ):
        bad(
            f"started {why}",
            "event_attribute_malformed",
            lambda h, k=key, v=value: _attrs(h, 0).__setitem__(k, v),
            srv,
        )
    bad(
        "scheduled startToCloseTimeout with content",
        "event_attribute_malformed",
        lambda h: _attrs(h, 1).__setitem__("startToCloseTimeout", marker.value),
        srv,
    )
    ok = _history(server=True)
    _attrs(ok, 0)["attempt"] = 1000
    _attrs(ok, 1)["startToCloseTimeout"] = "1234567.123456789s"
    check(
        "FTF-H027-P2-A",
        "attempt 1000 and a 7.9-digit duration are accepted",
        audit_history(CONTRACT, WID, ok).content_free,
    )
    bad(
        "two STARTED events",
        "history_started_twice",
        lambda h: h["history"]["events"].append(copy.deepcopy(h["history"]["events"][0])),
        srv,
    )
    bad(
        "server shape: two payloads in the bare list",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0)["input"].append(_attrs(h, 0)["input"][0]),
        srv,
    )
    bad(
        "server shape: raw content in the bare list",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0).__setitem__("input", [{"example": marker.value}]),
        srv,
    )
    bad(
        "server shape: empty bare list",
        "input_payload_not_declared",
        lambda h: _attrs(h, 0).__setitem__("input", []),
        srv,
    )
    bad(
        "a sticky task queue is not the declared queue",
        "task_queue_undeclared",
        lambda h: _attrs(h, 1).__setitem__(
            "taskQueue", {"kind": "TASK_QUEUE_KIND_STICKY", "name": "data-prep"}
        ),
        srv,
    )
    bad(
        "a normal queue with another name",
        "task_queue_undeclared",
        lambda h: _attrs(h, 0).__setitem__(
            "taskQueue", {"kind": "TASK_QUEUE_KIND_NORMAL", "name": "other"}
        ),
        srv,
    )
    bad(
        "undeclared workflow type",
        "workflow_type_undeclared",
        lambda h: _attrs(h, 0).__setitem__("workflowType", {"name": "other"}),
    )
    bad(
        "workflow type missing",
        "workflow_type_undeclared",
        lambda h: _attrs(h, 0).pop("workflowType"),
    )
    bad(
        "undeclared task queue",
        "task_queue_undeclared",
        lambda h: _attrs(h, 0).__setitem__("taskQueue", {"name": marker.value}),
    )
    bad(
        "task queue on a scheduled task",
        "task_queue_undeclared",
        lambda h: _attrs(h, 1).__setitem__("taskQueue", {"name": "other"}),
    )
    bad(
        "foreign identity",
        "identity_unexpected",
        lambda h: _attrs(h, 0).__setitem__("identity", marker.value),
    )
    bad(
        "foreign signal identity",
        "identity_unexpected",
        lambda h: _attrs(h, 2).__setitem__("identity", "x"),
    )
    bad(
        "header present",
        "header_present",
        lambda h: _attrs(h, 0).__setitem__("header", {"fields": {"x": marker.value}}),
    )
    bad(
        "signal header present",
        "header_present",
        lambda h: _attrs(h, 2).__setitem__("header", {"fields": {"x": 1}}),
    )
    bad(
        "search attributes present",
        "searchattributes_present",
        lambda h: _attrs(h, 0).__setitem__("searchAttributes", {"indexedFields": {"x": 1}}),
    )
    bad(
        "undeclared memo key",
        "memo_not_declared",
        lambda h: _attrs(h, 0)["memo"]["fields"].__setitem__("note", marker.value),
    )
    bad(
        "memo with content",
        "memo_not_declared",
        lambda h: _attrs(h, 0)["memo"]["fields"].__setitem__("meta", {"note": marker.value}),
    )
    bad("memo not a dict", "memo_not_declared", lambda h: _attrs(h, 0).__setitem__("memo", "x"))
    no_memo = WorkflowContract("dataset_import", "data-prep", INPUT, {"progress": SIGNAL})
    h = _history()
    audit = audit_history(no_memo, WID, h)
    check(
        "FTF-H027-P2-A",
        "a memo on a contract that declares none is a violation",
        "memo_not_declared" in audit.violations,
    )
    bad(
        "undeclared signal",
        "signal_payload_not_declared",
        lambda h: _attrs(h, 2).__setitem__("signalName", "other"),
    )
    bad(
        "signal name non-string",
        "signal_payload_not_declared",
        lambda h: _attrs(h, 2).__setitem__("signalName", 5),
    )
    bad(
        "signal with content",
        "signal_payload_not_declared",
        lambda h: _attrs(h, 2).__setitem__("input", {"payloads": [marker.value]}),
    )
    bad(
        "terminate reason is an exception message",
        "terminate_reason_not_sanitized",
        lambda h: _attrs(h, 3).__setitem__("reason", f"failed on row {marker.value}"),
    )
    bad(
        "terminate reason missing",
        "terminate_reason_not_sanitized",
        lambda h: _attrs(h, 3).pop("reason"),
    )
    for reason, why in (
        ('{"code":"x","correlation_id":"' + CID + '","m":"y"}', "extra key"),
        ('{"code":"Bad Code","correlation_id":"' + CID + '"}', "malformed code"),
        ('{"code":5,"correlation_id":"' + CID + '"}', "non-string code"),
        ('{"code":"x","correlation_id":"nope"}', "bad correlation id"),
        ('{"code":"x","correlation_id":5}', "non-string correlation id"),
        ('{"correlation_id":"' + CID + '", "code":"x"}', "non-canonical form"),
        ('["x"]', "JSON list"),
        ('{"code":"x","correlation_id":"' + CID + '"} ', "trailing space"),
        (' {"code":"x","correlation_id":"' + CID + '"}', "leading space"),
    ):
        bad(
            f"terminate reason {why}",
            "terminate_reason_not_sanitized",
            lambda h, r=reason: _attrs(h, 3).__setitem__("reason", r),
        )
    bad(
        "terminate details",
        "terminate_details_present",
        lambda h: _attrs(h, 3).__setitem__("details", {"payloads": [marker.value]}),
    )
    bad(
        "unexpected event type (activity result)",
        "event_type_unexpected",
        lambda h: h["history"]["events"].append(
            {
                "eventType": "EVENT_TYPE_ACTIVITY_TASK_COMPLETED",
                "activityTaskCompletedEventAttributes": {"result": {"payloads": [marker.value]}},
            }
        ),
    )
    bad("event not a dict", "event_malformed", lambda h: h["history"]["events"].append("x"))
    bad(
        "event with two attribute objects",
        "event_malformed",
        lambda h: h["history"]["events"][1].__setitem__("xEventAttributes", {}),
    )
    bad(
        "event attributes not a dict",
        "event_malformed",
        lambda h: h["history"]["events"][1].__setitem__(
            "workflowTaskScheduledEventAttributes", "x"
        ),
    )
    bad(
        "history does not start with STARTED",
        "history_does_not_start",
        lambda h: h["history"]["events"].insert(0, h["history"]["events"].pop(1)),
    )
    bad(
        "first event not a dict",
        "history_does_not_start",
        lambda h: h["history"]["events"].insert(0, "x"),
    )
    for doc, why in (
        ({}, "empty"),
        ({"history": {"events": []}}, "no events"),
        ([], "list"),
        ({"history": {"events": "x"}}, "events not a list"),
        ({"history": {"events": [{}] * 10_001}}, "over 10000 events"),
    ):
        audit = audit_history(CONTRACT, WID, doc)
        check(
            "FTF-H027-P2-A",
            f"unreadable history: {why}",
            audit.violations == ("history_unreadable",)
            and not audit.content_free
            and audit.event_count == 0,
        )
    big = _history()
    sched = big["history"]["events"][1]
    big["history"]["events"] = big["history"]["events"][:1] + [sched] * 9_999
    audit = audit_history(CONTRACT, WID, big)
    check(
        "FTF-H027-P2-A",
        "a 10000-event history is read (bound inclusive)",
        audit.content_free and audit.event_count == 10_000,
    )
    bad(
        "task queue with an extra key",
        "task_queue_undeclared",
        lambda h: _attrs(h, 0).__setitem__("taskQueue", {"name": "data-prep", "kind": "x"}),
    )
    check(
        "FTF-H027-P2-A",
        "audit of another kind's workflow id is refused",
        _raises(InvalidHistoryRequestError, audit_history, CONTRACT, f"other-{RUN}", _history()),
    )
    check(
        "FTF-H027-P2-A",
        "violations are sorted and unique",
        audit_history(CONTRACT, WID, {"history": {"events": ["x", "y"]}}).violations
        == ("event_malformed", "history_does_not_start"),
    )


MODULE = ROOT / "packages" / "security" / "temporal_history_policy.py"
FAULTS: list[tuple[str, str, str]] = [
    (
        "unknown attribute keys accepted",
        r"        if not set\(attrs\) <= _ATTRIBUTE_KEYS\[kind\]:\n",
        "        if False:\n",
    ),
    (
        "unknown event-level keys accepted",
        r"if not set\(event\) <= _EVENT_KEYS \| \{attrs_key\} or type",
        "if type",
    ),
    (
        "attributes key not bound to the event type",
        r"        attrs = event\.get\(attrs_key\)\n",
        "        attrs_key = next(\n"
        "            (k for k in event if k.endswith('EventAttributes')), attrs_key\n"
        "        )\n"
        "        attrs = event.get(attrs_key)\n",
    ),
    (
        "further pages ignored",
        r'        violations\.append\("history_incomplete"\)',
        "        pass",
    ),
    (
        "terminate identity unchecked",
        r"def _audit_terminated\(attrs: dict, out: list\[str\]\) -> int:\n"
        r'    if attrs\.get\("identity", _IDENTITY\) not in _IDENTITIES:\n',
        "def _audit_terminated(attrs: dict, out: list[str]) -> int:\n    if False:\n",
    ),
    (
        "server-written scalars unchecked",
        r"        if not _shape_ok\(attrs\):\n",
        "        if False:\n",
    ),
    (
        "started workflowId unchecked",
        r'    if attrs\.get\("workflowId", owned\) not in \(owned,\):\n',
        "    if False:\n",
    ),
    ("second STARTED accepted", r"    if started > 1:\n", "    if False:\n"),
    (
        "workflow type not checked",
        r'    if attrs\.get\("workflowType"\) != expected_type:\n'
        r'        out\.append\("workflow_type_undeclared"\)',
        "    if False:\n        pass",
    ),
    (
        "input payload not decoded",
        r"single is None or not _decodes\(contract\.input_schema, single\)",
        "single is None",
    ),
    (
        "signal payload not decoded",
        r"schema is None or single is None or not _decodes\(schema, single\)",
        "schema is None",
    ),
    (
        "terminate reason trusted",
        r'    if not ok:\n        out\.append\("terminate_reason_not_sanitized"\)',
        "    if False:\n        pass",
    ),
    ("unknown event types allowed", r"if kind not in ALLOWED_EVENT_TYPES:", "if False:"),
    (
        "header and search attributes ignored",
        r'out\.append\(f"\{key\.lower\(\)\}_present"\)',
        "pass",
    ),
    ("memo not checked", r'            out\.append\("memo_not_declared"\)', "            pass"),
    (
        "builder skips the codec",
        r"    data = encode_workflow_payload\(schema, fields\)",
        "    data = json.dumps(dict(fields)).encode()",
    ),
    (
        "terminate keeps the exception text",
        r'return \{"reason": reason, "identity": _IDENTITY\}',
        'return {"reason": reason + str(error), "identity": _IDENTITY}',
    ),
    (
        "workflow id ownership not checked",
        r"    if type\(workflow_id\) is not str or not workflow_id\.startswith\("
        r'contract\.kind \+ "-"\):\n'
        r"        raise InvalidHistoryRequestError\(",
        "    if type(workflow_id) is not str:\n        raise InvalidHistoryRequestError(",
    ),
    (
        "binary encoding accepted",
        r"        if metadata != \{\"encoding\": _JSON_PLAIN_B64\}:\n",
        "        if False:\n",
    ),
    (
        "undeclared signal accepted by the builder",
        r"signal_name not in checked\.signal_schemas:",
        "False:",
    ),
]


def run_faults() -> None:
    original = MODULE.read_text(encoding="utf-8")
    try:
        for description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement.replace("\\", "\\\\"), original, count=1)
            check("FTF-H027-P2-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            MODULE.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P2_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            finally:
                MODULE.write_text(original, encoding="utf-8")
            check(
                "FTF-H027-P2-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        MODULE.write_text(original, encoding="utf-8")
    check(
        "FTF-H027-P2-FAULT",
        "module restored byte-identical",
        MODULE.read_text(encoding="utf-8") == original,
    )


def main() -> int:
    test_contract()
    test_builders()
    test_audit()
    if os.environ.get("FTFH027P2_SUITE_FAULT") != "1" and not FAILURES:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P2: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P2: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
