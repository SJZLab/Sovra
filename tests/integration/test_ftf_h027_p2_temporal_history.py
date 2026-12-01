#!/usr/bin/env python3
"""FTF-H027-P2 -- real Temporal history inspection (§12) against the pinned temporalio/auto-setup.

Every call goes through FTF-H027-P1 `boundary_fetch` on the declared `history`
surface (the Temporal frontend HTTP API on 127.0.0.1:7243). There is no SDK:
none is in uv.lock and none is added.

  W1 clean: the worker holds a dataset record containing a canary. Only the
     record's uuid and sha256 go in through the codec. The workflow is started
     (with a memo), signalled and terminated with a sanitized failure of an
     exception whose message carries the canary. Its history and the
     namespace's visibility listing are fetched for real: `audit_history`
     reports it content-free and the canary is absent in every FTF-0905
     encoding (literal, base64, hex, url, fragmented).
  W0 refused: the canary as a field value is refused by the codec before any
     request, and Temporal really has no such workflow (404).
  W2 bypass: a worker that skips the builders posts a raw start whose input
     holds the canary. Temporal really stores it, so the scan of W2's real
     history finds the canary (a positive control: the inspection sees the
     plaintext the store really holds), and `audit_history` reports
     `input_payload_not_declared`. W2 shows that the boundary alone does not
     police content: the codec and the audit do.

A missing Temporal server, HTTP API or namespace FAILS this script, never skips it.
Disclosed: no DLQ, Temporal UI or Temporal backup is in the stack to inspect, and payloads
are not encrypted at rest by a payload codec. Process-scope network only (P3:
cluster).
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from packages.security.canary_secret_generator import (  # noqa: E402
    ENCODINGS,
    CanaryLeakedError,
    CanaryPlacementLedger,
    PlacementRecord,
    generate_canary,
)
from packages.security.egress_capture_verification import scan_store_for_canaries  # noqa: E402
from packages.security.privacy_boundary import (  # noqa: E402
    BOUNDARY_SURFACES,
    BoundaryTransportError,
    boundary_fetch,
    parse_private_boundary,
)
from packages.security.temporal_history_policy import (  # noqa: E402
    WorkflowContract,
    audit_history,
    build_signal_request,
    build_start_request,
    build_terminate_request,
    declared_workflow_id,
)
from packages.security.workflow_payload_policy import (  # noqa: E402
    PayloadField,
    PayloadRefusedError,
    PayloadSchema,
    encode_workflow_payload,
)

FAILURES: list[str] = []
NS = "default"
PORT = 7243
BASE = f"http://127.0.0.1:{PORT}/api/v1/namespaces/{NS}"


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


surfaces: dict[str, list] = {s: [] for s in BOUNDARY_SURFACES}
surfaces["history"] = [
    {
        "name": "temporal-http",
        "scheme": "http",
        "host": "127.0.0.1",
        "port": PORT,
        "network": "127.0.0.1/32",
    }
]
BOUNDARY = parse_private_boundary(
    {
        "schema_version": 1,
        "boundary_id": "ftf-h027-p2-ci",
        "profile": "zero_egress",
        "deployment": {
            "account": "github-actions-runner",
            "cluster": "none",
            "network": "runner-loopback",
            "storage": "temporal-postgres",
            "region": "runner",
            "operator_identities": ["ci-operator"],
        },
        "threat_model_exclusions": [
            "authorized_operator_access",
            "model_memorization",
            "privileged_host_compromise",
            "ciphertext_only_capture",
        ],
        "surfaces": surfaces,
    }
)
PROFILES: dict[str, Any] = {"organization_profile": "zero_egress", "project_profile": "zero_egress"}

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
CONTRACT = WorkflowContract("dataset_import", "ftf-h027-p2", INPUT, {"progress": SIGNAL}, MEMO)


def call(method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
    result = boundary_fetch(
        BOUNDARY,
        "history",
        BASE + path,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else None,
        body=json.dumps(body).encode() if body is not None else None,
        timeout=30,
        **PROFILES,
    )
    return result.status, result.body


def scan(data: bytes, marker: Any) -> tuple[bool, bool]:
    ledger = CanaryPlacementLedger({("pipeline_history", e) for e in ENCODINGS})
    placements = []
    for encoding in ENCODINGS:
        placement = PlacementRecord(marker.canary_id, "pipeline_history", encoding, "ftf-h027-p2")
        ledger.record_placement(placement)
        placements.append(placement)
    try:
        found = bool(scan_store_for_canaries(data, {marker.canary_id: marker}, placements, ledger))
    except CanaryLeakedError:
        return True, False
    try:
        ledger.assert_leak_test_complete()
        return found, True
    except Exception:  # noqa: BLE001
        return found, False


class _Coded(Exception):
    code = "dataset_quality_not_clear"


def wait_ready() -> None:
    deadline = time.monotonic() + 300
    last = "no response"
    while time.monotonic() < deadline:
        try:
            status, _ = call("GET", "")
            if status == 200:
                return
            last = f"status {status}"
        except BoundaryTransportError:
            last = "transport failure"
        time.sleep(3)
    print(
        f"FTF-H027-P2 integration: Temporal HTTP API never ready ({last}) -- FAILING, not skipping"
    )
    sys.exit(1)


def history(workflow_id: str) -> tuple[int, bytes]:
    return call("GET", f"/workflows/{workflow_id}/history")


def main() -> None:
    wait_ready()
    marker = generate_canary()
    record = json.dumps({"text": f"patient note {marker.value}", "label": "x"}).encode()
    dataset_id = str(uuid.uuid4())
    fields = {
        "dataset_id": dataset_id,
        "source_sha256": hashlib.sha256(record).hexdigest(),
        "rows": 1,
    }

    # --- W1 clean -------------------------------------------------------------
    w1 = declared_workflow_id(CONTRACT, str(uuid.uuid4()))
    status, body = call(
        "POST",
        f"/workflows/{w1}",
        build_start_request(
            CONTRACT, w1, str(uuid.uuid4()), fields, {"project_id": str(uuid.uuid4())}
        ),
    )
    check("FTF-H027-P2-ACC", f"W1 really started (HTTP {status})", status == 200)
    status, _ = call(
        "POST",
        f"/workflows/{w1}/signal/progress",
        build_signal_request(CONTRACT, w1, "progress", {"state": "running"}),
    )
    check("FTF-H027-P2-ACC", f"W1 really signalled (HTTP {status})", status == 200)
    status, _ = call(
        "POST",
        f"/workflows/{w1}/terminate",
        build_terminate_request(_Coded(f"row 1: {marker.value}"), correlation_id=str(uuid.uuid4())),
    )
    check("FTF-H027-P2-ACC", f"W1 really terminated (HTTP {status})", status == 200)
    status, raw1 = history(w1)
    check("FTF-H027-P2-ACC", f"W1 history really read (HTTP {status})", status == 200)
    doc1 = json.loads(raw1) if status == 200 else {}
    types = [e.get("eventType") for e in doc1.get("history", {}).get("events", [])]
    print("W1 event types:", types)
    audit1 = audit_history(CONTRACT, w1, doc1)
    print("W1 audit:", audit1)
    if not audit1.content_free:
        # W1 holds no canary (asserted below), so its real shape is safe to print.
        for event in doc1.get("history", {}).get("events", []):
            print("W1 event:", json.dumps(event, sort_keys=True)[:1500])
    check("FTF-H027-P2-ACC", "W1 history is content-free under its contract", audit1.content_free)
    check(
        "FTF-H027-P2-ACC",
        "W1 history holds the start, signal and terminate events",
        {
            "EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
            "EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED",
            "EVENT_TYPE_WORKFLOW_EXECUTION_TERMINATED",
        }
        <= set(types),
    )
    check(
        "FTF-H027-P2-ACC",
        "W1 history really holds the codec payload (not vacuous)",
        dataset_id.encode() in raw1
        or base64.b64encode(encode_workflow_payload(INPUT, fields)) in raw1,
    )
    found, complete = scan(raw1, marker)
    check(
        "FTF-H027-P2-ACC",
        "W1 history holds no canary in any encoding (complete coverage)",
        not found and complete,
    )
    status, listing = call("GET", "/workflows")
    check("FTF-H027-P2-ACC", f"visibility listing really read (HTTP {status})", status == 200)
    check(
        "FTF-H027-P2-ACC", "the visibility listing names W1 (not vacuous)", w1.encode() in listing
    )
    l_found, l_complete = scan(listing, marker)
    check("FTF-H027-P2-ACC", "the visibility listing holds no canary", not l_found and l_complete)

    # --- W0 refused by the codec before any request --------------------------
    w0 = declared_workflow_id(CONTRACT, str(uuid.uuid4()))
    refused = False
    try:
        build_start_request(CONTRACT, w0, str(uuid.uuid4()), {**fields, "dataset_id": marker.value})
    except PayloadRefusedError:
        refused = True
    check("FTF-H027-P2-ACC", "W0: content as a field value is refused by the codec", refused)
    status, _ = history(w0)
    check(
        "FTF-H027-P2-ACC",
        f"W0: Temporal really has no such workflow (HTTP {status})",
        status == 404,
    )

    # --- W2 bypass: raw content posted straight through the boundary ---------
    w2 = declared_workflow_id(CONTRACT, str(uuid.uuid4()))
    raw_body = {
        "workflowId": w2,
        "workflowType": {"name": "dataset_import"},
        "taskQueue": {"name": "ftf-h027-p2"},
        "identity": "sovra-boundary",
        "requestId": str(uuid.uuid4()),
        "input": {"payloads": [{"example": record.decode()}]},
    }
    status, _ = call("POST", f"/workflows/{w2}", raw_body)
    check(
        "FTF-H027-FAULT", f"W2: the bypass really reached Temporal (HTTP {status})", status == 200
    )
    status, raw2 = history(w2)
    found2, _ = scan(raw2, marker)
    check(
        "FTF-H027-FAULT",
        "W2: the scan of the real history finds the canary (positive control)",
        status == 200 and found2,
    )
    audit2 = audit_history(CONTRACT, w2, json.loads(raw2) if status == 200 else {})
    print("W2 audit:", audit2)
    check(
        "FTF-H027-FAULT",
        "W2: the audit reports input_payload_not_declared",
        "input_payload_not_declared" in audit2.violations and not audit2.content_free,
    )
    check(
        "FTF-H027-FAULT",
        "W2: the audit report itself echoes no content",
        marker.value not in repr(audit2),
    )
    call(
        "POST",
        f"/workflows/{w2}/terminate",
        build_terminate_request(_Coded(), correlation_id=str(uuid.uuid4())),
    )

    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P2 integration: {len(FAILURES)} failure(s)")
        sys.exit(1)
    print("FTF-H027-P2 integration: all checks passed")


if __name__ == "__main__":
    main()
