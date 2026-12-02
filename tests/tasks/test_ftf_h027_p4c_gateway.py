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
import time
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
from packages.security.outbound_guard import OutboundGuardError, StreamCutError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402

FAILURES: list[str] = []
# `scripts/mutation_gate.py` edits the real modules in place and re-runs this file once per
# mutant; the self-injected faults below would race that and only repeat its work, so they
# step aside there (the FTF-0616-F1 / FTF-0617 precedent).
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")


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
            if state.mode == "stall" and streamed:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", "4000")
                self.end_headers()
                self.wfile.write(b'data: {"choices": []}\n\n')
                self.wfile.flush()
                time.sleep(3)
                self.close_connection = True
                return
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


# FTF-H027-P4c-B: the gateway's API key is read from the secret backend, which is itself
# routed on the `secrets` surface, so every boundary here declares it there; the gateway
# routing and refusal under test is unchanged.
SECRET_EP = {
    "name": "openbao",
    "scheme": "http",
    "host": "127.0.0.1",
    "port": SECRET_PORT,
    "network": "127.0.0.1/32",
}


def _boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces["secrets"] = [SECRET_EP]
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
        # Control-plane ruling: the frozen FTF-1201 contract keeps `unavailable`, and the
        # refusal is told apart only by its one exact detail constant (FTF-H027-F1).
        return (
            getattr(value, "value", value) == "unavailable"
            and detail == litellm_registration_capability_detection.REFUSED_BY_POLICY_DETAIL
        )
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
                f"on gateway (its key on secrets) only, and is not a denial ({routed})",
                GATEWAY.requests > before_req
                and len(surfaces) > before_surf
                # the gateway call on `gateway`, its API-key read on `secrets` (P4c-B)
                and set(surfaces[before_surf:]) == {"gateway", "secrets"}
                and not _is_denial(routed, denial),
            )
            for label, boundary in (
                ("nothing declared (the committed manifest)", _boundary()),
                ("declared only on judge", _boundary(judge=[EP])),
            ):
                with _ProcessBoundary(boundary):
                    before = GATEWAY.requests
                    events_before = len(pb.refusal_events())
                    refused = state_of(call())
                    events = pb.refusal_events()[events_before:]
                check(
                    "FTF-H027-P4C-SEP" if "judge" in label else "FTF-H027-P4C-GW",
                    f"{family}: {label} is the family's typed denial, with no request "
                    f"({refused})",
                    _is_denial(refused, denial) and GATEWAY.requests == before,
                )
                check(
                    "FTF-H027-P4C-EVT",
                    f"{family}: {label} records exactly one boundary refusal event on the "
                    f"gateway surface -- one attempt, never retried ({events})",
                    len(events) == 1 and events[0][0] == "gateway",
                )
    finally:
        pb.open_boundary_stream = real_open


def test_env_gate() -> None:
    """Both halves of each gateway transport's lazy gate, each in a fresh process with the
    boundary module not yet loaded: with SOVRA_PRIVATE_BOUNDARY naming the committed manifest
    (gateway: []) the call is refused with no request; with no variable it reaches the
    gateway and never imports the boundary module."""
    calls = {
        "gateway_fetch": "g.gateway_fetch(BASE + '/v1/models', policy, method='GET')",
        "gateway_stream_fetch": (
            "g.gateway_stream_fetch(BASE + '/v1/chat/completions', policy, method='POST', "
            "body=b'{\"stream\": true}').close()"
        ),
    }
    manifest = ROOT / "infra" / "policies" / "private_data_plane.yaml"
    base_env = {k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"}
    for name, call in calls.items():
        script = (
            "import ipaddress, json, sys\n"
            f"sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'apps' / 'api')!r}]\n"
            f"BASE = {BASE!r}\n"
            "from packages.litellm_client import gateway_transport as g\n"
            "from packages.security.url_policy import ConnectionPolicy\n"
            "before = 'packages.security.privacy_boundary' in sys.modules\n"
            f"policy = ConnectionPolicy(name='gw', allowed_schemes=frozenset({{'http'}}), "
            f"allowed_ports=frozenset({{{PORT}}}), "
            "explicit_private_allowlist=(ipaddress.ip_network('127.0.0.1/32'),))\n"
            "try:\n"
            f"    {call}\n"
            "    outcome = 'answered'\n"
            "except Exception as exc:  # noqa: BLE001\n"
            "    outcome = type(exc).__name__\n"
            "after = 'packages.security.privacy_boundary' in sys.modules\n"
            "print(json.dumps({'before': before, 'after': after, 'outcome': outcome}))\n"
        )
        for label, env, expected in (
            (
                "variable set",
                {**base_env, "SOVRA_PRIVATE_BOUNDARY": str(manifest)},
                {"before": False, "after": True, "outcome": "OutboundPolicyError"},
            ),
            ("no variable", base_env, {"before": False, "after": False, "outcome": "answered"}),
        ):
            before = GATEWAY.requests
            proc = subprocess.run(
                [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120
            )
            lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
            result = json.loads(lines[-1]) if lines else {}
            reached = GATEWAY.requests - before
            check(
                "FTF-H027-P4C-GW",
                f"{name}, {label}, boundary module not loaded: {expected['outcome']}, "
                f"{reached} request(s) ({result or proc.stderr[-400:]})",
                result == expected and reached == (1 if expected["outcome"] == "answered" else 0),
            )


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


def test_stream_probe_parity() -> None:
    """Review round 2 (B1): through the boundary the streaming probe classifies a mid-stream
    failure exactly as it does without one -- a cut-off stream is TRUNCATED_STREAM and a
    stalled one TIMEOUT -- and never lets an exception escape (FTF-0211)."""
    probe_args = {**PROBE, "timeout": 1.0}
    for mode, expected in (("truncate", "truncated_stream"), ("stall", "timeout")):
        states: dict[str, Any] = {}
        for label, boundary in (("plain", None), ("boundary", _boundary(gateway=[EP]))):
            GATEWAY.mode = mode
            try:
                if boundary is None:
                    result = real_streaming_probe.probe_stream_chat(**probe_args)
                else:
                    with _ProcessBoundary(boundary):
                        result = real_streaming_probe.probe_stream_chat(**probe_args)
                states[label] = getattr(result.state, "value", result.state)
            except BaseException as exc:  # noqa: BLE001 - an escape is the failure
                states[label] = f"raised {type(exc).__name__}"
            finally:
                GATEWAY.mode = "ok"
        check(
            "FTF-H027-P4C-STR",
            f"streaming probe, {mode}: {expected} with and without the boundary ({states})",
            states == {"plain": expected, "boundary": expected},
        )
    with _ProcessBoundary(_boundary(gateway=[EP])):
        before = GATEWAY.requests
        # FTF-H027-P4c-B: the boundary now enforces a total deadline with the plain path's
        # watchdog (proven by tests/tasks/test_ftf_h027_p4c_b.py), so a gateway call with one
        # goes through instead of being refused.
        stream = gateway_transport.gateway_stream_fetch(
            f"{BASE}/v1/chat/completions", POLICY, method="POST", body=b"{}", deadline=5.0
        )
        with stream:
            status = stream.status
    check(
        "FTF-H027-P4C-STR",
        "a gateway call with a total deadline goes through the boundary and is answered",
        status == 200 and GATEWAY.requests == before + 1,
    )


def test_registration_refusal_label() -> None:
    """Control-plane ruling on the frozen contract 12 enum: the refusal keeps the public
    `unavailable`, told apart by one exact detail constant that no outage ever carries."""
    import ast

    detect = litellm_registration_capability_detection
    constant = detect.REFUSED_BY_POLICY_DETAIL
    check(
        "FTF-H027-P4C-REG",
        "the refusal detail constant is exactly the ruled text",
        constant == "gateway destination is not authorized by policy",
    )
    closed = ConnectionPolicy(
        name="gw-closed",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({1}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    )
    outage = detect.detect_registration_capability(
        base_url="http://127.0.0.1:1",
        secret_ref=SECRET_REF,
        secret_config=SECRETS,
        policy=closed,
    )
    check(
        "FTF-H027-P4C-REG",
        f"a real connection failure is unavailable with a different detail ({outage.detail!r})",
        getattr(outage.state, "value", None) == "unavailable" and outage.detail != constant,
    )
    with _ProcessBoundary(_boundary()):
        refused = detect.detect_registration_capability(**COMMON)
    check(
        "FTF-H027-P4C-REG",
        "a refused destination is unavailable with exactly the refusal constant",
        getattr(refused.state, "value", None) == "unavailable" and refused.detail == constant,
    )
    source = ROOT / "packages" / "litellm_client" / f"{detect.__name__.rsplit('.', 1)[1]}.py"
    strings = [
        node.value
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    check(
        "FTF-H027-P4C-REG",
        "the refusal text appears once in the module (the constant), never as an outage detail",
        strings.count(constant) == 1,
    )


def test_transport_failure_is_not_a_refusal() -> None:
    gone = {**EP, "port": 1}
    with _ProcessBoundary(_boundary(gateway=[gone])):
        before = len(pb.refusal_events())
        exc: BaseException | None = None
        try:
            gateway_transport.gateway_fetch(
                "http://127.0.0.1:1/v1/models",
                ConnectionPolicy(
                    name="gw-1",
                    allowed_schemes=frozenset({"http"}),
                    allowed_ports=frozenset({1}),
                    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
                ),
            )
        except BaseException as e:  # noqa: BLE001
            exc = e
        after = pb.refusal_events()[before:]
    check(
        "FTF-H027-P4C-EVT",
        "a failed in-boundary connection is an outage (OutboundGuardError) and records no "
        f"refusal event ({after})",
        type(exc) is OutboundGuardError and after == (),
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
        "a streamed gateway answer cut off with declared bytes owed is a failed fetch "
        "(StreamCutError, an OutboundGuardError and a ConnectionError), never a complete stream",
        type(exc) is StreamCutError
        and isinstance(exc, OutboundGuardError)
        and isinstance(exc, ConnectionError),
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
    "registration": ROOT
    / "packages"
    / "litellm_client"
    / "litellm_registration_capability_detection.py",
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
    (
        "registration",
        "the registration refusal carries an outage detail",
        r"            REFUSED_BY_POLICY_DETAIL,\n            checked_at,",
        '            "gateway connection failed",\n            checked_at,',
    ),
    (
        "boundary",
        "a stream refusal records no event",
        r"    except BOUNDARY_REFUSALS as exc:\n        _record_refusal\(surface, exc\)\n"
        r"        raise\n\n\ndef _open_stream",
        "    except BOUNDARY_REFUSALS as exc:\n        raise\n\n\ndef _open_stream",
    ),
    (
        "stream",
        "the probe misreads a cut-off stream",
        r"    if isinstance\(exc, StreamCutError\):\n",
        "    if False:\n",
    ),
    (
        "boundary",
        "a mid-stream socket failure wrapped instead of passed through",
        r"        except OSError:\n            # A socket failure",
        "        except OSError:\n            raise StreamCutError('wrapped') from None\n"
        "            # A socket failure",
    ),
    (
        "boundary",
        "a cut-off stream raised as a bare OutboundGuardError",
        r"            raise StreamCutError\(" r'"in-boundary stream ended before',
        '            raise OutboundGuardError("in-boundary stream ended before',
    ),
    (
        "boundary",
        "a transport failure recorded as a refusal",
        r"    if isinstance\(exc, BoundaryTransportError\):\n        # A failed",
        "    if False:\n        # A failed",
    ),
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
    test_env_gate()
    test_judge_on_gateway_refused()
    test_registration_refusal_label()
    test_stream_probe_parity()
    test_transport_failure_is_not_a_refusal()
    test_stream_truncation()
    if (
        os.environ.get("FTFH027P4C_GW_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-A gateway: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-A gateway: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
