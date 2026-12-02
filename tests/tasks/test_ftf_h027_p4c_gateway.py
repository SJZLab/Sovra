#!/usr/bin/env python3
"""FTF-H027-P4c-A -- every LiteLLM gateway call family through the `gateway` surface.

Control-plane ruling (2026-12-02): one routed-against-refused proof per call family against
a local OpenAI-compatible stand-in, plus the surface separation between `gateway` and
`judge`. For each family's public entry point, with a real local stand-in gateway and a real
local OpenBao-shaped secret backend:

  routed   the stand-in is declared on `gateway`: the call reaches it, through the boundary
           on `gateway` only (counted at `open_boundary_stream`), and is not a denial;
  refused  nothing declared (`gateway: []`, as in the committed manifest): the family's own
           typed denial, and the stand-in receives no request;
  judge    the stand-in declared only on `judge`: still refused for a gateway call (and the
           judge transport is refused for an endpoint declared only on `gateway`).

Criterion ids FTF-H027-P4C-GW (routing and refusal), FTF-H027-P4C-SEP (surface separation),
FTF-H027-P4C-STR (streamed truncation). Self-injected faults (FAULTS) must turn it RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p4c_gateway.py
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.litellm_client import (  # noqa: E402
    connection_validation,
    gateway_transport,
    litellm_registration_capability_detection,
    model_group_info_optional_enrichment,
    real_chat_probe,
    real_constrained_decoding_probe,
    real_streaming_probe,
    real_structured_output_probe,
    real_tool_call_probe,
    route_attestation,
    v1_model_info_enrichment,
    v1_models_discovery,
)
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.outbound_guard import OutboundGuardError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


class _Gateway:
    requests = 0
    mode = "ok"


def _gateway() -> tuple[int, _Gateway]:
    state = _Gateway()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            state.requests += 1
            streamed = b'"stream": true' in raw or b'"stream":true' in raw
            if state.mode == "truncate" and streamed:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", "4000")
                self.end_headers()
                self.wfile.write(b'data: {"choices": []}\n\n')
                self.close_connection = True
                return
            if streamed:
                body = b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\ndata: [DONE]\n\n'
                ctype = "text/event-stream"
            else:
                body = json.dumps(
                    {
                        "data": [{"id": "m1", "model_name": "m1"}],
                        "object": "list",
                        "user_info": {"user_role": "internal_user"},
                        "model": "m1",
                        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                    }
                ).encode()
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        do_GET = _answer  # noqa: N815
        do_POST = _answer  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *_a: None  # type: ignore[method-assign]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


def _secret_backend() -> int:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(
                {"data": {"data": {"api_key": "sk-gateway-test"}, "metadata": {"version": 1}}}
            ).encode()
            self.send_response(200 if self.headers.get("X-Vault-Token") == "t" else 403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


PORT, GATEWAY = _gateway()
SECRET_PORT = _secret_backend()
BASE = f"http://127.0.0.1:{PORT}"
SECRETS = OpenBaoConfig(address=f"http://127.0.0.1:{SECRET_PORT}", token="t")
SECRET_REF = "openbao://secret/litellm/org1/api_key"
POLICY = ConnectionPolicy(
    name="gw",
    allowed_schemes=frozenset({"http"}),
    allowed_ports=frozenset({PORT}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
)


def _boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c-gateway",
            "profile": "zero_egress",
            "deployment": {
                "account": "a",
                "cluster": "none",
                "network": "lo",
                "storage": "s",
                "region": "r",
                "operator_identities": ["op"],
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


EP = {"name": "gw", "scheme": "http", "host": "127.0.0.1", "port": PORT, "network": "127.0.0.1/32"}


class _ProcessBoundary:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


COMMON: dict[str, Any] = {
    "base_url": BASE,
    "secret_ref": SECRET_REF,
    "secret_config": SECRETS,
    "policy": POLICY,
}
PROBE: dict[str, Any] = {**COMMON, "model_id": "m1", "approved_model_ids": frozenset({"m1"})}
_GUARD = "__import__('packages.security.outbound_guard', fromlist=['x'])"

# (family, call, state of the result, the family's typed denial)
FAMILIES: list[tuple[str, Callable[[], Any], Callable[[Any], Any], str]] = [
    (
        "connection validation",
        lambda: connection_validation.validate_connection(**COMMON),
        lambda r: r.inference_state,
        "destination_denied",
    ),
    (
        "catalog discovery",
        lambda: v1_models_discovery.discover_models(**COMMON),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "model-info enrichment",
        lambda: v1_model_info_enrichment.enrich_visible_models(**COMMON, visible_model_ids=("m1",)),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "model-group enrichment",
        lambda: model_group_info_optional_enrichment.enrich_visible_model_groups(
            **COMMON, visible_model_ids=("m1",), capability_supported=True
        ),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "registration capability",
        lambda: litellm_registration_capability_detection.detect_registration_capability(**COMMON),
        lambda r: (r.state, getattr(r, "detail", None)),
        "registration-denial",
    ),
    (
        "chat probe",
        lambda: real_chat_probe.probe_chat(**PROBE),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "streaming probe",
        lambda: real_streaming_probe.probe_stream_chat(**PROBE),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "tool-call probe",
        lambda: real_tool_call_probe.probe_tool_call(**PROBE),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "structured-output probe",
        lambda: real_structured_output_probe.probe_structured_output(**PROBE),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "constrained-decoding probe",
        lambda: real_constrained_decoding_probe.probe_constrained_choice(**PROBE),
        lambda r: r.state,
        "destination_denied",
    ),
    (
        "route attestation",
        lambda: route_attestation.attest_route(**PROBE),
        lambda r: r.state,
        "destination_denied",
    ),
]


def _is_denial(state: Any, expected: str) -> bool:
    if expected == "registration-denial":
        value, detail = state
        # The frozen FTF-1201 contract has no denial value: the refusal is UNAVAILABLE
        # with the policy reason as its detail (reported to the Control plane).
        return getattr(value, "value", value) == "unavailable" and "policy" in (detail or "")
    return getattr(state, "value", state) == expected


def test_families() -> None:
    surfaces: list[str] = []
    real_open = pb.open_boundary_stream

    def counting(*args: Any, **kwargs: Any) -> Any:
        surfaces.append(str(args[1]))
        return real_open(*args, **kwargs)

    pb.open_boundary_stream = counting
    try:
        for family, call, state_of, denial in FAMILIES:
            with _ProcessBoundary(_boundary(gateway=[EP])):
                before_req, before_surf = GATEWAY.requests, len(surfaces)
                routed = state_of(call())
            check(
                "FTF-H027-P4C-GW",
                f"{family}: declared on gateway, it reaches the gateway through the boundary "
                f"on gateway only, and is not a denial ({routed})",
                GATEWAY.requests > before_req
                and len(surfaces) > before_surf
                and set(surfaces[before_surf:]) == {"gateway"}
                and not _is_denial(routed, denial),
            )
            for label, boundary in (
                ("nothing declared (the committed manifest)", _boundary()),
                ("declared only on judge", _boundary(judge=[EP])),
            ):
                with _ProcessBoundary(boundary):
                    before = GATEWAY.requests
                    refused = state_of(call())
                check(
                    "FTF-H027-P4C-SEP" if "judge" in label else "FTF-H027-P4C-GW",
                    f"{family}: {label} is the family's typed denial, with no request "
                    f"({refused})",
                    _is_denial(refused, denial) and GATEWAY.requests == before,
                )
    finally:
        pb.open_boundary_stream = real_open


def test_judge_on_gateway_refused() -> None:
    from workers.evaluation import llm_judge_grader as judge

    url = f"{BASE}/v1/models"
    with _ProcessBoundary(_boundary(gateway=[EP])):
        before = GATEWAY.requests
        exc: BaseException | None = None
        try:
            judge._judge_fetch(url, POLICY)
        except BaseException as e:  # noqa: BLE001
            exc = e
    check(
        "FTF-H027-P4C-SEP",
        "the judge transport is refused for an endpoint declared only on gateway",
        type(exc) is OutboundPolicyError and GATEWAY.requests == before,
    )
    with _ProcessBoundary(_boundary(judge=[EP])):
        exc = None
        try:
            gateway_transport.gateway_fetch(url, POLICY)
        except BaseException as e:  # noqa: BLE001
            exc = e
    check(
        "FTF-H027-P4C-SEP",
        "the gateway transport is refused for an endpoint declared only on judge",
        type(exc) is OutboundPolicyError,
    )
    check(
        "FTF-H027-P4C-SEP",
        "gateway and judge are separate surfaces, both policed under their FTF-0901 kinds",
        pb.SURFACE_TO_EFFECT_SURFACE["gateway"] == "model"
        and pb.SURFACE_TO_EFFECT_SURFACE["judge"] == "judge",
    )
    committed = pb.load_private_boundary(ROOT / "infra" / "policies" / "private_data_plane.yaml")
    check(
        "FTF-H027-P4C-GW",
        "the committed manifest declares the gateway surface, empty",
        committed.surfaces["gateway"] == (),
    )


def test_stream_truncation() -> None:
    with _ProcessBoundary(_boundary(gateway=[EP])):
        GATEWAY.mode = "truncate"
        exc: BaseException | None = None
        try:
            with gateway_transport.gateway_stream_fetch(
                f"{BASE}/v1/chat/completions",
                POLICY,
                method="POST",
                body=b'{"stream": true}',
                timeout=5,
            ) as stream:
                while stream.read_chunk(4096):
                    pass
        except BaseException as e:  # noqa: BLE001
            exc = e
        finally:
            GATEWAY.mode = "ok"
    check(
        "FTF-H027-P4C-STR",
        "a streamed gateway answer cut off with declared bytes owed is a failed fetch, "
        "never a complete stream",
        type(exc) is OutboundGuardError,
    )
    with _ProcessBoundary(_boundary(gateway=[EP])):
        with gateway_transport.gateway_stream_fetch(
            f"{BASE}/v1/chat/completions",
            POLICY,
            method="POST",
            body=b'{"stream": true}',
            timeout=5,
        ) as stream:
            chunks = b""
            while True:
                chunk = stream.read_chunk(4096)
                if not chunk:
                    break
                chunks += chunk
            stream.close()
            after_close = stream.read_chunk(4096)
    check(
        "FTF-H027-P4C-STR",
        "a whole streamed answer reads to its end, and reading after close returns nothing",
        chunks.endswith(b"data: [DONE]\n\n") and after_close == b"",
    )


TARGETS = {
    "transport": ROOT / "packages" / "litellm_client" / "gateway_transport.py",
    "boundary": ROOT / "packages" / "security" / "privacy_boundary.py",
    "chat": ROOT / "packages" / "litellm_client" / "real_chat_probe.py",
    "stream": ROOT / "packages" / "litellm_client" / "real_streaming_probe.py",
    "manifest": ROOT / "infra" / "policies" / "private_data_plane.yaml",
}

FAULTS: list[tuple[str, str, str, str]] = [
    (
        "transport",
        "the gateway calls skip the boundary",
        r"    if not _boundary_may_apply\(\):\n        return guarded_fetch\(",
        "    if True:\n        return guarded_fetch(",
    ),
    (
        "transport",
        "streamed gateway calls skip the boundary",
        r"    if not _boundary_may_apply\(\):\n        return guarded_stream_fetch\(",
        "    if True:\n        return guarded_stream_fetch(",
    ),
    (
        "transport",
        "gateway traffic on the judge surface",
        r'GATEWAY_SURFACE = "gateway"',
        'GATEWAY_SURFACE = "judge"',
    ),
    (
        "chat",
        "a probe calls the guard directly",
        r"        response = gateway_fetch\(",
        f"        response = {_GUARD}.guarded_fetch(",
    ),
    (
        "stream",
        "the streaming probe calls the guard directly",
        r"        stream = gateway_stream_fetch\(",
        f"        stream = {_GUARD}.guarded_stream_fetch(",
    ),
    ("boundary", "gateway policed as judge", r'"gateway": "model",', '"gateway": "judge",'),
    (
        "boundary",
        "a cut-off stream ends quietly",
        r"        if not data and size != 0 and \(response\.length or 0\) > 0:\n",
        "        if False:\n",
    ),
    ("manifest", "the committed manifest drops the gateway surface", r"  gateway: \[\]\n", ""),
]


def run_faults() -> None:
    originals = {name: path.read_text(encoding="utf-8") for name, path in TARGETS.items()}
    try:
        for target, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(
                pattern, replacement.replace("\\", "\\\\"), originals[target], count=1
            )
            check("FTF-H027-P4C-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            TARGETS[target].write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4C_GW_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                TARGETS[target].write_text(originals[target], encoding="utf-8")
            check(
                "FTF-H027-P4C-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for name, text in originals.items():
            TARGETS[name].write_text(text, encoding="utf-8")
    for name, text in originals.items():
        check(
            "FTF-H027-P4C-FAULT",
            f"restored byte-identical: {TARGETS[name].name}",
            TARGETS[name].read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    pb._RUNTIME.clear()
    test_families()
    test_judge_on_gateway_refused()
    test_stream_truncation()
    if os.environ.get("FTFH027P4C_GW_SUITE_FAULT") != "1" and not FAILURES:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-A gateway: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-A gateway: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
