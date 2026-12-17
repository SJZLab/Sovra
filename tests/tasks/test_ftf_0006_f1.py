"""FTF-0006-F1 -- OpenTelemetry traces and a Prometheus endpoint, proven on the real API.

DB-free: the real `create_app()` runs under uvicorn (`app.main:create_app --factory`, exactly the
deployed command) with a database URL it never connects to, a private boundary manifest written
here, and a real OTLP/HTTP receiver on loopback that decodes what it is sent with the OTLP
protobuf definitions. Requests that need no database (no session: 401; an unknown path: 404) are
enough for every clause below.

  E1  `encode_spans` writes only the content-free fields, and refuses anything else.
  E2  `send_boundary_spans` reaches a declared telemetry endpoint; an undeclared one, or a span
      with content, is refused before any socket.
  C1  start-time settings: the traces URL, unsupported OTLP settings, the loopback-only bind.
  C2  under an enforced boundary an undeclared OTEL_EXPORTER_OTLP_ENDPOINT stops the start
      (typed, visible), in-process and through the real deployed command.
  T1  the capped traceparent parse.
  L1  live, boundary enforced: a valid incoming traceparent parents the exported server span
      (the client's sampled flag is ignored); a malformed, oversized or duplicated one starts a
      fresh trace and never fails the request; the header changes no answer and is never
      echoed; a canary in the path, query, headers, body, tracestate and baggage reaches neither
      the OTLP export nor /metrics; /metrics is served on the loopback listener only, with route
      templates as labels; CORS admits the traceparent header; a collector that goes away is a
      counted failed export, never "exported".
  L2  live, no boundary: export goes through the H006 guard to a loopback collector; a
      non-loopback metrics bind stops the start.
  B1  browser reports stay excluded (FTF-H027 C14 ruling): no Report-To, Reporting-Endpoints,
      NEL or CSP report directive in the web app's policy or headers.

Run: python3 tests/tasks/test_ftf_0006_f1.py
"""

from __future__ import annotations

import http.server
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
API_ROOT = ROOT / "apps" / "api"
for entry in (str(ROOT), str(API_ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (  # noqa: E402
    ExportTraceServiceRequest,
)
from packages.security import otlp_spans  # noqa: E402
from packages.security import privacy_boundary as pb  # noqa: E402

from app.config import observability_telemetry as ot  # noqa: E402

CRITERION = "FTF-0006-F1"
CANARY = "CANARY0006F1zq"
FAILURES: list[str] = []
WEB_ORIGIN_PORT = 3999
IDP_PORT = 3998
GATEWAY_PORT = 3997


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CRITERION}-{label}]{'' if ok else ' ' + detail}")
    if not ok:
        FAILURES.append(label)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# --- a real OTLP/HTTP receiver ------------------------------------------------------------------


class Receiver:
    """Accepts OTLP/HTTP trace posts on loopback and keeps each raw body."""

    def __init__(self, status: int = 200) -> None:
        bodies: list[tuple[str, str, bytes]] = []
        self.bodies = bodies
        self.status = status
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                bodies.append(
                    (self.path, self.headers.get("Content-Type", ""), self.rfile.read(length))
                )
                self.send_response(receiver.status)
                if 300 <= receiver.status < 400:
                    self.send_header("Location", "http://127.0.0.1:9/v1/traces")
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: object) -> None:
                return None

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_port)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def spans(self) -> list[tuple[str, str, Any]]:
        out = []
        for _path, _ctype, body in list(self.bodies):
            request = ExportTraceServiceRequest.FromString(body)
            for resource in request.resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        out.append((span.trace_id.hex(), span.parent_span_id.hex(), span))
        return out

    def raw(self) -> bytes:
        return b"".join(body for _p, _c, body in list(self.bodies))


def manifest(
    path: Path, telemetry_port: int | None, *, data_port: int = 1, web_port: int = WEB_ORIGIN_PORT
) -> Path:
    telemetry = (
        "[]"
        if telemetry_port is None
        else "\n    - {name: collector, scheme: http, host: 127.0.0.1, port: "
        f"{telemetry_port}, network: 127.0.0.1/32}}"
    )
    path.write_text(
        f"""schema_version: 1
boundary_id: ftf-0006-f1-proof
profile: zero_egress
deployment:
  account: proof
  cluster: none
  network: loopback
  storage: none
  region: local
  operator_identities: [proof-operator]
threat_model_exclusions:
  - authorized_operator_access
  - model_memorization
  - privileged_host_compromise
  - ciphertext_only_capture
surfaces:
  source: []
  preview: []
  data:
    - {{name: postgres, scheme: tcp, host: 127.0.0.1, port: {data_port}, network: 127.0.0.1/32}}
  embedding: []
  training: []
  judge: []
  registry: []
  history: []
  browser:
    - {{name: web, scheme: http, host: 127.0.0.1, port: {web_port}, network: 127.0.0.1/32}}
  telemetry: {telemetry}
  identity:
    - {{name: idp, scheme: http, host: 127.0.0.1, port: {IDP_PORT}, network: 127.0.0.1/32}}
  gateway:
    - {{name: gateway, scheme: http, host: 127.0.0.1, port: {GATEWAY_PORT}, network: 127.0.0.1/32}}
  secrets: []
  review: []
""",
        encoding="utf-8",
    )
    return path


def api_env(web_port: int = WEB_ORIGIN_PORT, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SOVRA_", "OTEL_"))}
    env.update(
        {
            "SOVRA_ENVIRONMENT": "staging",
            "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:unused@127.0.0.1:1/sovra",
            "SOVRA_LITELLM_GATEWAY_URL": f"http://127.0.0.1:{GATEWAY_PORT}",
            "SOVRA_PRIVACY_POLICY": "standard",
            "SOVRA_TLS_VERIFY": "true",
            "SOVRA_MAX_TRAINING_BUDGET_USD": "5",
            "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://proof/litellm",
            "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://proof/db",
            "SOVRA_OIDC_ISSUER": f"http://127.0.0.1:{IDP_PORT}",
            "SOVRA_OIDC_CLIENT_ID": "proof",
            "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://proof/oidc",
            "SOVRA_OIDC_REDIRECT_URI": f"http://127.0.0.1:{web_port}/auth/callback",
            "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": f"http://127.0.0.1:{IDP_PORT}/authorize",
            "SOVRA_OIDC_TOKEN_ENDPOINT": f"http://127.0.0.1:{IDP_PORT}/token",
            "SOVRA_OIDC_JWKS_URI": f"http://127.0.0.1:{IDP_PORT}/jwks",
            "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://proof/session",
            "SOVRA_OIDC_ALLOWED_ORIGIN": f"http://127.0.0.1:{web_port}",
            "SOVRA_OIDC_CLIENT_SECRET_VALUE": "proof-only-client-secret",
            "SOVRA_SESSION_SIGNING_KEY_VALUE": "proof-only-signing-key",
            "PYTHONPATH": f"{ROOT}{os.pathsep}{API_ROOT}",
        }
    )
    env.update(extra)
    return env


class Api:
    """The deployed command: uvicorn app.main:create_app --factory."""

    def __init__(self, env: dict[str, str], port: int | None = None) -> None:
        self.port = free_port() if port is None else port
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--no-server-header",
            ],
            cwd=API_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def wait_ready(self) -> bool:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return False
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return True
            except OSError:
                time.sleep(0.1)
        return False

    def exit_output(self, timeout: float = 60) -> tuple[int | None, str]:
        try:
            out, _ = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            out, _ = self.proc.communicate()
        return self.proc.returncode, out

    def stop(self) -> str:
        self.proc.terminate()
        return self.exit_output(30)[1]

    def request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=body, method=method, headers=headers or {}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers.items()), err.read()


def scrape(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
        return resp.read().decode("utf-8")


def wait_for(predicate: Callable[[], bool], timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return bool(predicate())


def sample(text: str, name: str, **labels: str) -> float:
    want = ",".join(f'{k}="{v}"' for k, v in labels.items())
    for line in text.splitlines():
        if line.startswith(f"{name}{{{want}}} ") or (not labels and line.startswith(f"{name} ")):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def non_loopback_addresses() -> list[str]:
    """This host's own non-loopback IPv4 addresses (the route's source address, the hostname's)."""
    found: set[str] = set()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # no packet is sent for a UDP connect
            found.add(probe.getsockname()[0])
    except OSError:
        pass
    try:
        found.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    return sorted(a for a in found if not a.startswith("127.") and a != "0.0.0.0")


# --- I1: in process ---------------------------------------------------------------------------


async def _drive(obs: ot.Observability, app: Any, method: str = "GET") -> None:
    middleware = ot.ObservabilityMiddleware(app, obs)
    scope = {"type": "http", "method": method, "path": "/x", "headers": []}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: Any) -> None:
        return None

    try:
        await middleware(scope, receive, send)
    except RuntimeError:
        pass


def _answering(status: int) -> Any:
    async def app(_scope: Any, _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return app


async def _raising(_scope: Any, _receive: Any, _send: Any) -> None:
    raise RuntimeError("handler failed")


def registry_text(obs: ot.Observability) -> str:
    from prometheus_client import generate_latest

    return generate_latest(obs.metrics.registry).decode("utf-8")


def check_in_process(tmp: Path) -> None:
    import asyncio

    # The listener is bound to the parsed loopback host, and gone after stop().
    obs = ot.configure_observability(None, {"SOVRA_METRICS_BIND": "127.0.0.1:0"})
    obs.start(frozenset())
    address = obs.metrics_address
    check(
        "I1-listener-bound-loopback",
        address is not None and address[0] == "127.0.0.1",
        repr(address),
    )
    port = address[1] if address else 0
    check("I1-listener-serves", "sovra_http_server_requests" in scrape(port))
    for other in non_loopback_addresses():
        try:
            socket.create_connection((other, port), 2).close()
            check("I1-listener-loopback-only", False, f"reachable on {other}")
        except OSError:
            check("I1-listener-loopback-only", True)
    obs.stop()
    try:
        scrape(port)
        check("I1-listener-stops", False, "still serving after stop()")
    except OSError:
        check("I1-listener-stops", True)
    # The address in use: typed, never a bare OSError.
    holder = ot.configure_observability(None, {"SOVRA_METRICS_BIND": "127.0.0.1:0"})
    holder.start(frozenset())
    held = holder.metrics_address[1] if holder.metrics_address else 0
    clash = ot.configure_observability(None, {"SOVRA_METRICS_BIND": f"127.0.0.1:{held}"})
    try:
        clash.start(frozenset())
        check("I1-listener-in-use", False, "a second listener started")
        clash.stop()
    except ot.MetricsListenerUnavailableError as exc:
        check("I1-listener-in-use", exc.code == "metrics_listener_unavailable")
    holder.stop()

    # A 5xx answer and an unhandled exception are error spans with their error code.
    receiver = Receiver()
    try:
        obs = ot.configure_observability(
            None, {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.port}"}
        )
        for app in (_answering(200), _answering(503), _raising):
            asyncio.run(_drive(obs, app))
        assert obs.tracer_provider is not None
        obs.tracer_provider.force_flush()
        spans = [s for _t, _p, s in receiver.spans()]
        by_code = {
            tuple((kv.key, kv.value.string_value) for kv in s.attributes): s.status.code
            for s in spans
        }
        error = spans[0].status.STATUS_CODE_ERROR if spans else -1
        ok = spans[0].status.STATUS_CODE_OK if spans else -1
        check("I1-span-ok", by_code.get(()) == ok, repr(by_code))
        check("I1-span-5xx", by_code.get((("error.type", "http_5xx"),)) == error, repr(by_code))
        check(
            "I1-span-exception",
            by_code.get((("error.type", "unhandled_exception"),)) == error,
            repr(by_code),
        )
        text = registry_text(obs)
        check(
            "I1-5xx-counted",
            sample(
                text,
                "sovra_http_server_requests_total",
                method="GET",
                route="unmatched",
                status_class="5xx",
            )
            == 2,
            text[-600:],
        )
        obs.stop()
    finally:
        receiver.close()

    # A label value outside its closed set: route `unmatched`, method/status `other`, counted.
    metrics = ot._Metrics()
    metrics.set_routes(frozenset({"/declared"}))
    metrics.observe_request("GET", "/not/declared", 200, 0.01)
    metrics.observe_request("BREW", "/declared", 999, 0.01)
    from prometheus_client import generate_latest

    text = generate_latest(metrics.registry).decode("utf-8")
    check(
        "I1-route-unmatched",
        sample(
            text,
            "sovra_http_server_requests_total",
            method="GET",
            route="unmatched",
            status_class="2xx",
        )
        == 1,
        text[-600:],
    )
    check(
        "I1-method-status-other",
        sample(
            text,
            "sovra_http_server_requests_total",
            method="other",
            route="/declared",
            status_class="other",
        )
        == 1,
    )
    for metric in ("route", "method", "status_class"):
        check(
            "I1-refused-counted-" + metric,
            sample(text, "sovra_metric_labels_refused_total", metric=metric) == 1,
        )
    check("I1-no-raw-values", "/not/declared" not in text and "BREW" not in text)

    # A span the SDK hands over without a context or a timestamp is refused, never encoded.
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext, TraceFlags

    context = SpanContext(int(TRACE, 16), int(SPAN, 16), False, TraceFlags(1))
    for label, incomplete in (
        ("no context", ReadableSpan(name="http_get", start_time=1, end_time=2)),
        ("no start", ReadableSpan(name="http_get", context=context, end_time=2)),
        ("no end", ReadableSpan(name="http_get", context=context, start_time=1)),
    ):
        try:
            ot._export_span(incomplete)
            check("I1-incomplete-span", False, f"{label}: exported")
        except otlp_spans.InvalidExportSpanError:
            check("I1-incomplete-span", True)
    whole = ot._export_span(
        ReadableSpan(name="http_get", context=context, start_time=1, end_time=2)
    )
    check(
        "I1-whole-span",
        (whole.trace_id, whole.span_id, whole.parent_span_id) == (TRACE, SPAN, None),
    )

    # The unbounded guard policy admits only the endpoint's own private literal, never metadata.
    import ipaddress as _ip

    policy = ot._guard_policy("http://127.0.0.1:4318/v1/traces")
    check(
        "I1-policy-literal",
        policy.explicit_private_allowlist == (_ip.ip_network("127.0.0.1/32"),)
        and policy.allowed_ports == frozenset({4318}),
    )
    for metadata in ("http://169.254.169.254:80/v1/traces", "http://[fe80::1]:4318/v1/traces"):
        check(
            "I1-policy-no-metadata",
            ot._guard_policy(metadata).explicit_private_allowlist == (),
            metadata,
        )
    check(
        "I1-policy-name",
        ot._guard_policy("http://localhost:4318/v1/traces").explicit_private_allowlist == (),
    )

    # A guard refusal (a name resolving to loopback, not admitted) is counted refused, not failed.
    receiver = Receiver()
    try:
        obs = ot.configure_observability(
            None, {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://localhost:{receiver.port}"}
        )
        asyncio.run(_drive(obs, _answering(200)))
        assert obs.tracer_provider is not None
        obs.tracer_provider.force_flush()
        text = registry_text(obs)
        check(
            "I1-refused-counted",
            sample(text, "sovra_trace_export_batches_total", outcome="refused") == 1
            and sample(text, "sovra_trace_export_batches_total", outcome="failed") == 0
            and not receiver.bodies,
            text[-400:],
        )
        obs.stop()
    finally:
        receiver.close()

    # A boundary refusal at export time (an exporter built for an undeclared URL, which the
    # start check normally stops) is counted refused, and nothing is sent.
    receiver = Receiver()
    try:
        refusing = pb.load_private_boundary(manifest(tmp / "refuse-export.yaml", None))
        obs = ot.Observability(
            metrics_bind=("127.0.0.1", 0),
            traces_url=f"http://127.0.0.1:{receiver.port}/v1/traces",
            boundary=refusing,
        )
        asyncio.run(_drive(obs, _answering(200)))
        assert obs.tracer_provider is not None
        obs.tracer_provider.force_flush()
        text = registry_text(obs)
        check(
            "I1-boundary-refused-counted",
            sample(text, "sovra_trace_export_batches_total", outcome="refused") == 1
            and sample(text, "sovra_trace_export_batches_total", outcome="failed") == 0
            and not receiver.bodies,
            text[-400:],
        )
        obs.stop()
    finally:
        receiver.close()

    # A collector that answers 500 or a redirect: a counted failure, never "exported" (Law 17),
    # with no boundary (the H006 guard) and through the boundary.
    for status in (500, 302):
        for bounded in (False, True):
            receiver = Receiver(status)
            try:
                boundary = (
                    pb.load_private_boundary(manifest(tmp / f"c{status}.yaml", receiver.port))
                    if bounded
                    else None
                )
                obs = ot.configure_observability(
                    boundary, {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.port}"}
                )
                asyncio.run(_drive(obs, _answering(200)))
                assert obs.tracer_provider is not None
                obs.tracer_provider.force_flush()
                text = registry_text(obs)
                label = f"{status} {'boundary' if bounded else 'guard'}"
                check("I1-collector-reached", len(receiver.bodies) == 1, label)
                check(
                    "I1-collector-failed",
                    sample(text, "sovra_trace_export_batches_total", outcome="failed") == 1,
                    label,
                )
                check(
                    "I1-collector-not-exported",
                    sample(text, "sovra_trace_export_batches_total", outcome="exported") == 0,
                    label,
                )
                obs.stop()
            finally:
                receiver.close()


# --- E1, E2 ---------------------------------------------------------------------------------------

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN = "00f067aa0ba902b7"


def span(**overrides: object) -> otlp_spans.ExportSpan:
    fields: dict[str, object] = {
        "trace_id": TRACE,
        "span_id": "a3ce929d0e0e4736",
        "parent_span_id": SPAN,
        "name": "http_get",
        "kind": "server",
        "start_unix_nano": 1_700_000_000_000_000_000,
        "end_unix_nano": 1_700_000_000_250_000_000,
        "status": "error",
        "error_code": "http_5xx",
    }
    fields.update(overrides)
    return otlp_spans.ExportSpan(**fields)  # type: ignore[arg-type]


def check_encoding() -> None:
    body = otlp_spans.encode_spans("sovra-api", [span()])
    request = ExportTraceServiceRequest.FromString(body)
    resource = request.resource_spans[0]
    attrs = {kv.key: kv.value.string_value for kv in resource.resource.attributes}
    encoded = resource.scope_spans[0].spans[0]
    check("E1-resource", attrs == {"service.name": "sovra-api"}, repr(attrs))
    check(
        "E1-fields",
        encoded.trace_id.hex() == TRACE
        and encoded.parent_span_id.hex() == SPAN
        and encoded.span_id.hex() == "a3ce929d0e0e4736"
        and encoded.name == "http_get"
        and encoded.kind == encoded.SPAN_KIND_SERVER
        and encoded.end_time_unix_nano - encoded.start_time_unix_nano == 250_000_000
        and encoded.status.code == encoded.status.STATUS_CODE_ERROR
        and [(kv.key, kv.value.string_value) for kv in encoded.attributes]
        == [("error.type", "http_5xx")]
        and not encoded.events
        and not encoded.links,
        str(encoded),
    )
    refused = {
        "content in name": span(name=f"GET /x?q={CANARY}"),
        "content in error code": span(error_code=f"boom {CANARY}"),
        "uppercase trace id": span(trace_id=TRACE.upper()),
        "zero trace id": span(trace_id="0" * 32),
        "short span id": span(span_id="abc"),
        "zero parent": span(parent_span_id="0" * 16),
        "end before start": span(end_unix_nano=1),
        "bool timestamp": span(start_unix_nano=True),
        "unknown kind": span(kind="client"),
        "unknown status": span(status="unset"),
    }
    for label, bad in refused.items():
        try:
            otlp_spans.encode_spans("sovra-api", [bad])
            check("E1-refuse", False, f"{label}: encoded")
        except otlp_spans.InvalidExportSpanError as exc:
            check("E1-refuse", CANARY not in str(exc), f"{label}: message echoes input")
    for label, args in {
        "unknown service": ("other", [span()]),
        "empty batch": ("sovra-api", []),
        "oversized batch": ("sovra-api", [span()] * (otlp_spans.MAX_SPANS_PER_EXPORT + 1)),
        "not an ExportSpan": ("sovra-api", [{"trace_id": TRACE}]),
    }.items():
        try:
            otlp_spans.encode_spans(*args)  # type: ignore[arg-type]
            check("E1-refuse-batch", False, f"{label}: encoded")
        except otlp_spans.InvalidExportSpanError:
            check("E1-refuse-batch", True)


def check_boundary_send(tmp: Path) -> None:
    receiver = Receiver()
    try:
        boundary = pb.load_private_boundary(manifest(tmp / "send.yaml", receiver.port))
        url = f"http://127.0.0.1:{receiver.port}/v1/traces"
        result = pb.send_boundary_spans(
            boundary, url, "sovra-api", [span()], **pb.boundary_profiles(boundary)
        )
        check("E2-declared", result.status == 200 and len(receiver.bodies) == 1, str(result.status))
        path, ctype, body = receiver.bodies[0]
        check(
            "E2-body",
            path == "/v1/traces"
            and ctype == "application/x-protobuf"
            and body == otlp_spans.encode_spans("sovra-api", [span()]),
            f"{path} {ctype}",
        )
        before = len(receiver.bodies)
        other = free_port()
        try:
            pb.send_boundary_spans(
                boundary,
                f"http://127.0.0.1:{other}/v1/traces",
                "sovra-api",
                [span()],
                **pb.boundary_profiles(boundary),
            )
            check("E2-undeclared", False, "an undeclared collector was posted to")
        except pb.BOUNDARY_REFUSALS:
            # zero_egress: FTF-0901 refuses the external route before the boundary's own check.
            check("E2-undeclared", len(receiver.bodies) == before)
        try:
            pb.send_boundary_spans(
                boundary, url, "sovra-api", [span(name=CANARY)], **pb.boundary_profiles(boundary)
            )
            check("E2-content", False, "a span with content was posted")
        except otlp_spans.InvalidExportSpanError:
            check("E2-content", len(receiver.bodies) == before, "a socket was opened")
        # The raw-body rule still holds for every other caller of the telemetry surface.
        try:
            pb.boundary_fetch(
                boundary,
                "telemetry",
                url,
                method="POST",
                body=b"x",
                **pb.boundary_profiles(boundary),
            )
            check("E2-raw-refused", False, "a raw body was posted on telemetry")
        except pb.RawTelemetryRefusedError:
            check("E2-raw-refused", len(receiver.bodies) == before)
    finally:
        receiver.close()


# --- C1, C2, T1 -----------------------------------------------------------------------------------


def check_config(tmp: Path) -> None:
    check(
        "C1-url",
        ot.traces_url("http://collector.internal:4318")
        == "http://collector.internal:4318/v1/traces",
    )
    check(
        "C1-url-slash",
        ot.traces_url("https://c.internal:4318/otlp/") == "https://c.internal:4318/otlp/v1/traces",
    )
    longest = "http://c.internal/" + "p" * (2048 - len("http://c.internal/"))
    check("C1-url-longest", ot.traces_url(longest) == f"{longest}/v1/traces")
    for bad in (
        None,
        "http://:4318",
        longest + "p",
        "HTTP://c:4318",
        "ftp://c:21",
        "http://u:p@c:4318",
        "http://c:4318/?a=1",
        "http://c:4318/#f",
        "c:4318",
        "",
        "http://c :4318",
        f"http://c/{CANARY}\n",
        "http://c:0",
        "http://c:99999",
    ):
        try:
            ot.traces_url(bad)
            check("C1-url-refused", False, repr(bad))
        except ot.TelemetryEndpointInvalidError as exc:
            check(
                "C1-url-refused",
                CANARY not in str(exc) and exc.code == "telemetry_endpoint_invalid",
            )
    for name in (
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    ):
        try:
            ot.configure_observability(None, {name: "x"})
            check("C1-unsupported", False, name)
        except ot.TelemetrySettingUnsupportedError:
            check("C1-unsupported", True)
    try:
        ot.configure_observability(None, {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"})
        check("C1-protocol", False, "grpc accepted")
    except ot.TelemetrySettingUnsupportedError:
        check("C1-protocol", True)
    check(
        "C1-bind-default", ot.configure_observability(None, {}).metrics_bind == ("127.0.0.1", 9464)
    )
    check("C1-bind-v6", ot.parse_metrics_bind("[::1]:9464") == ("::1", 9464))
    check("C1-bind-ephemeral", ot.parse_metrics_bind("127.0.0.1:0") == ("127.0.0.1", 0))
    check("C1-bind-top-port", ot.parse_metrics_bind("127.0.0.1:65535") == ("127.0.0.1", 65535))
    check("C1-bind-loopback-range", ot.parse_metrics_bind("127.8.9.10:9") == ("127.8.9.10", 9))
    bad_binds: tuple[object, ...] = (
        None,
        9464,
        "0.0.0.0:9464",
        "10.0.0.5:9464",
        "[::]:9464",
        "localhost:9464",
        "127.0.0.1",
        "127.0.0.1:65536",
        "127.000.0.1:9464",
        ":9464",
        "[::ffff:127.0.0.1]:9464",
        "",
    )
    for bad_bind in bad_binds:
        try:
            ot.parse_metrics_bind(bad_bind)
            check("C1-bind-refused", False, repr(bad_bind))
        except ot.MetricsBindRefusedError as exc:
            check("C1-bind-refused", exc.code == "metrics_bind_not_loopback")
    # C2: the boundary rule, in process.
    receiver_port = free_port()
    declared = pb.load_private_boundary(manifest(tmp / "c2-declared.yaml", receiver_port))
    empty = pb.load_private_boundary(manifest(tmp / "c2-empty.yaml", None))
    endpoint = f"http://127.0.0.1:{receiver_port}"
    obs = ot.configure_observability(declared, {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint})
    check("C2-declared", obs.traces_url == f"{endpoint}/v1/traces" and obs.tracer is not None)
    obs.stop()
    for label, boundary, value in (
        ("empty surface", empty, endpoint),
        ("other port", declared, f"http://127.0.0.1:{free_port()}"),
        ("other host spelling", declared, f"http://localhost:{receiver_port}"),
        ("other scheme", declared, f"https://127.0.0.1:{receiver_port}"),
    ):
        try:
            ot.configure_observability(boundary, {"OTEL_EXPORTER_OTLP_ENDPOINT": value})
            check("C2-undeclared", False, f"{label}: accepted")
        except ot.TelemetryEndpointNotPermittedError as exc:
            check(
                "C2-undeclared",
                exc.code == "telemetry_endpoint_not_permitted_by_private_boundary"
                and "127.0.0.1" not in str(exc),
                label,
            )
    none = ot.configure_observability(None, {})
    check("C2-unset", none.traces_url is None and none.tracer is None)


def check_traceparent_parse() -> None:
    good = f"00-{TRACE}-{SPAN}-01".encode()
    check("T1-valid", ot.parse_traceparent([(b"traceparent", good)]) == (TRACE, SPAN))
    check(
        "T1-unsampled-still-parsed",
        ot.parse_traceparent([(b"traceparent", good[:-2] + b"00")]) == (TRACE, SPAN),
    )
    check("T1-absent", ot.parse_traceparent([(b"x-other", b"1")]) is None)
    cases = {
        "oversize": [good + b"-extra", b"0" * 4096],
        "malformed": [
            good.upper(),
            b"ff" + good[2:],
            b"01" + good[2:],
            good.replace(b"-", b"_"),
            good[:-1],
            b"\xff" * 55,
        ],
        "zero_id": [f"00-{'0' * 32}-{SPAN}-01".encode(), f"00-{TRACE}-{'0' * 16}-01".encode()],
    }
    for reason, values in cases.items():
        for value in values:
            got = ot.parse_traceparent([(b"traceparent", value)])
            check("T1-rejected", got == reason, f"{value[:60]!r}: {got!r}")
    check(
        "T1-duplicate",
        ot.parse_traceparent([(b"traceparent", good), (b"Traceparent", good)]) == "duplicate",
    )


# --- edges (mutation gate) ---------------------------------------------------------------------


def check_edges() -> None:
    """The boundaries each rule draws, one case per side (mutation-gate survivors on #1424)."""
    import asyncio
    import ipaddress as _ip

    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext, SpanKind, TraceFlags

    # traceparent: one byte short of the fixed length is malformed, never parsed
    good = f"00-{TRACE}-{SPAN}-01".encode()
    check("X1-traceparent-short", ot.parse_traceparent([(b"traceparent", good[1:])]) == "malformed")

    # timestamps: each side of 0 < t <= 2**63-1 and the type rule, the span otherwise valid
    top = 2**63 - 1
    for label, start, end, accepted in (
        ("zero start", 0, 1, False),
        ("negative start", -1, 1, False),
        ("bool start", True, 2, False),
        ("float start", 1.0, 2, False),
        ("string start", "1", 2, False),
        ("start one", 1, 2, True),
        ("end at the maximum", top - 1, top, True),
        ("end past the maximum", top - 1, top + 1, False),
        ("start equal to end", 5, 5, True),
    ):
        try:
            otlp_spans.encode_spans(
                "sovra-api", [span(start_unix_nano=start, end_unix_nano=end, error_code=None)]
            )
            got = True
        except otlp_spans.InvalidExportSpanError:
            got = False
        except TypeError:
            got = None  # a raw TypeError is not the typed refusal
        check("X1-timestamp", got is accepted, f"{label}: {got}")
    # a kind or service that only differs by case or whitespace is not in the closed set
    for label, bad in (("kind upper", span(kind="SERVER")), ("kind padded", span(kind=" server"))):
        try:
            otlp_spans.encode_spans("sovra-api", [bad])
            check("X1-kind-exact", False, f"{label}: encoded")
        except otlp_spans.InvalidExportSpanError:
            check("X1-kind-exact", True)
    for service in ("SOVRA-API", " sovra-api"):
        try:
            otlp_spans.encode_spans(service, [span()])
            check("X1-service-exact", False, f"{service!r}: encoded")
        except otlp_spans.InvalidExportSpanError:
            check("X1-service-exact", True)
    # a batch of exactly MAX_SPANS_PER_EXPORT spans is encoded (one more is refused, E1)
    full = [span(error_code=None)] * otlp_spans.MAX_SPANS_PER_EXPORT
    try:
        otlp_spans.encode_spans("sovra-api", full)
        check("X1-full-batch", True)
    except otlp_spans.InvalidExportSpanError:
        check("X1-full-batch", False, "a full batch was refused")
    check(
        "X1-error-message",
        str(otlp_spans.InvalidExportSpanError())
        == "a span is outside the content-free export shape",
    )

    # the SDK span's kind: a server span is "server", anything else "internal"
    context = SpanContext(int(TRACE, 16), int(SPAN, 16), False, TraceFlags(1))
    server = ot._export_span(
        ReadableSpan(
            name="http_get", context=context, kind=SpanKind.SERVER, start_time=1, end_time=2
        )
    )
    internal = ot._export_span(
        ReadableSpan(
            name="http_get", context=context, kind=SpanKind.INTERNAL, start_time=1, end_time=2
        )
    )
    check("X1-span-kind", (server.kind, internal.kind) == ("server", "internal"))

    # guard policy: default ports by scheme, a private (not loopback) literal admitted, its name
    https = ot._guard_policy("https://collector.example/v1/traces")
    plain = ot._guard_policy("http://collector.example/v1/traces")
    check(
        "X1-policy-default-ports",
        https.allowed_ports == frozenset({443}) and plain.allowed_ports == frozenset({80}),
        f"{https.allowed_ports} {plain.allowed_ports}",
    )
    private = ot._guard_policy("http://10.0.0.5:4318/v1/traces")
    check(
        "X1-policy-private-literal",
        private.explicit_private_allowlist == (_ip.ip_network("10.0.0.5/32"),),
    )
    check("X1-policy-name", private.name == "otlp-trace-export")

    # export: only a 2xx answer is exported; 300 is a counted failure
    for status, expected in (
        (200, "exported"),
        (299, "exported"),
        (300, "failed"),
        (199, "failed"),
    ):
        metrics = ot._Metrics()

        class Scripted(ot.BoundarySpanExporter):
            """A collector that answers `status` (the real export path otherwise)."""

            answer = status

            def _send(self, spans: Sequence[otlp_spans.ExportSpan]) -> int:
                return self.answer

        exporter = Scripted("http://127.0.0.1:9/v1/traces", None, metrics)
        result = exporter.export(
            [ReadableSpan(name="http_get", context=context, start_time=1, end_time=2)]
        )
        from opentelemetry.sdk.trace.export import SpanExportResult

        text = registry_text_of(metrics)
        check(
            "X1-export-status",
            (result is SpanExportResult.SUCCESS) == (expected == "exported")
            and sample(text, "sovra_trace_export_batches_total", outcome=expected) == 1,
            f"{status}: {result}",
        )

    # the middleware: an unhandled exception is re-raised (never swallowed), and a 500 answer is
    # an error span (http_5xx) exactly like any larger 5xx
    receiver = Receiver()
    try:
        obs = ot.configure_observability(
            None, {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{receiver.port}"}
        )
        middleware = ot.ObservabilityMiddleware(_raising, obs)

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message: Any) -> None:
            return None

        scope = {"type": "http", "method": "GET", "path": "/x", "headers": []}
        try:
            asyncio.run(middleware(scope, receive, send))
            check("X1-exception-reraised", False, "the handler's exception was swallowed")
        except RuntimeError:
            check("X1-exception-reraised", True)
        # a non-HTTP scope (lifespan, websocket) passes straight through: not counted, no span
        quiet = ot.configure_observability(None, {})
        seen: list[str] = []

        async def lifespan(scope: Any, _receive: Any, _send: Any) -> None:
            seen.append(scope["type"])

        asyncio.run(
            ot.ObservabilityMiddleware(lifespan, quiet)({"type": "lifespan"}, receive, send)
        )
        counted = registry_text(quiet)
        check(
            "X1-non-http-untouched",
            seen == ["lifespan"] and "sovra_http_server_requests_total{" not in counted,
            counted[-400:],
        )
        asyncio.run(_drive(obs, _answering(500)))
        assert obs.tracer_provider is not None
        obs.tracer_provider.force_flush()
        codes = [
            tuple((kv.key, kv.value.string_value) for kv in s.attributes)
            for _t, _p, s in receiver.spans()
        ]
        check("X1-500-is-error", (("error.type", "http_5xx"),) in codes, repr(codes))
        obs.stop()
    finally:
        receiver.close()


def registry_text_of(metrics: Any) -> str:
    from prometheus_client import generate_latest

    return generate_latest(metrics.registry).decode("utf-8")


# --- L1, L2 ---------------------------------------------------------------------------------------


def check_live_boundary(tmp: Path) -> None:
    receiver = Receiver()
    metrics_port = free_port()
    boundary_file = manifest(tmp / "live.yaml", receiver.port)
    api = Api(
        api_env(
            SOVRA_PRIVATE_BOUNDARY=str(boundary_file),
            OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.port}",
            SOVRA_METRICS_BIND=f"127.0.0.1:{metrics_port}",
        )
    )
    output = ""
    try:
        if not api.wait_ready():
            check("L1-start", False, api.exit_output(5)[1][-2000:])
            return
        check("L1-start", True)
        protected = "/api/v1/organizations/11111111-1111-1111-1111-111111111111/projects"
        # A valid parent, with the client's sampled flag off: the server still records and the
        # exported span is its child.
        status, headers, body = api.request(
            "GET", protected, {"traceparent": f"00-{TRACE}-{SPAN}-00"}
        )
        check("L1-valid-answer", status == 401, str(status))
        check("L1-not-echoed", TRACE not in json.dumps(headers) + body.decode("utf-8", "replace"))
        check(
            "L1-valid-parent",
            wait_for(lambda: any(t == TRACE and p == SPAN for t, p, _s in receiver.spans())),
            str(receiver.spans()),
        )
        # The header is never identity: no traceparent, another one, and a hostile one give the
        # same answer, byte for byte.
        baseline = api.request("GET", protected)
        for value in (f"00-{'1' * 32}-{'2' * 16}-01", "x" * 4096, f"00-{TRACE}-{SPAN}-01 admin"):
            other = api.request("GET", protected, {"traceparent": value})
            check(
                "L1-same-answer",
                (other[0], other[2]) == (baseline[0], baseline[2]),
                f"{value[:40]!r}: {other[0]}",
            )
        # Malformed, oversized and duplicated values: a fresh trace, never a failure.
        bad_values = {"oversize": "f" * 300, "malformed": f"00-{TRACE.upper()}-{SPAN}-01"}
        for reason, value in bad_values.items():
            status, _h, _b = api.request("GET", "/no-such-route", {"traceparent": value})
            check("L1-bad-answer", status == 404, f"{reason}: {status}")
        # Two traceparent headers (urllib folds names, so a raw request).
        with socket.create_connection(("127.0.0.1", api.port), 5) as raw_sock:
            raw_sock.sendall(
                (
                    f"GET /no-such-route HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    f"traceparent: 00-{'3' * 32}-{SPAN}-01\r\n"
                    f"traceparent: 00-{'4' * 32}-{SPAN}-01\r\n"
                    "Connection: close\r\n\r\n"
                ).encode()
            )
            reply = raw_sock.recv(4096).decode("latin-1")
        check("L1-duplicate-answer", reply.startswith("HTTP/1.1 404"), reply[:40])
        # The canary everywhere a client can write.
        canary_headers = {
            "X-Canary": CANARY,
            "User-Agent": CANARY,
            "tracestate": f"vendor={CANARY}",
            "baggage": f"user={CANARY}",
            "traceparent": f"00-{'5' * 32}-{SPAN}-01",
        }
        api.request(
            "POST", f"/{CANARY}/x?token={CANARY}", canary_headers, f'{{"p":"{CANARY}"}}'.encode()
        )
        api.request("GET", f"{protected}?q={CANARY}", canary_headers)
        # CORS admits the traceparent header from the web origin.
        status, headers, _b = api.request(
            "OPTIONS",
            protected,
            {
                "Origin": f"http://127.0.0.1:{WEB_ORIGIN_PORT}",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "traceparent",
            },
        )
        allowed = {
            h.strip().lower() for h in headers.get("access-control-allow-headers", "").split(",")
        }
        check("L1-cors", status == 200 and "traceparent" in allowed, f"{status} {allowed}")
        check("L1-public-no-metrics", api.request("GET", "/metrics")[0] == 404)
        rejected_trace_ids = {"f" * 32, TRACE.upper(), "3" * 32, "4" * 32, "1" * 32}
        check(
            "L1-fresh-trace",
            wait_for(lambda: sum(1 for _t, p, _s in receiver.spans() if p == "") >= 4),
            str(len(receiver.spans())),
        )
        exported = receiver.spans()
        check(
            "L1-bad-not-parent",
            not any(t in rejected_trace_ids - {"1" * 32} for t, _p, _s in exported),
        )
        check("L1-good-parent-kept", any(t == "1" * 32 for t, _p, _s in exported))
        check(
            "L1-otlp-no-canary",
            CANARY.encode() not in receiver.raw()
            and b"vendor=" not in receiver.raw()
            and b"user=" not in receiver.raw(),
        )
        check(
            "L1-otlp-names",
            {s.name for _t, _p, s in exported} <= {"http_get", "http_post", "http_options"},
            str({s.name for _t, _p, s in exported}),
        )
        # A client-chosen HTTP method is never a label value: it is `other`, counted refused.
        # TRACE: a standard method outside the closed set (uvicorn's httptools parser, used
        # whenever it is installed, refuses a non-standard method before the app sees it).
        with socket.create_connection(("127.0.0.1", api.port), 5) as raw_sock:
            raw_sock.sendall(
                f"TRACE {protected} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                "Connection: close\r\n\r\n".encode()
            )
            raw_sock.recv(4096)
        # The middleware records the request after the response starts: wait for it.
        wait_for(
            lambda: sample(
                scrape(metrics_port), "sovra_metric_labels_refused_total", metric="method"
            )
            >= 1
        )
        text = scrape(metrics_port)
        check(
            "L1-method-other",
            sample(
                text,
                "sovra_http_server_requests_total",
                method="other",
                route="/api/v1/organizations/{organization_id}/projects",
                status_class="4xx",
            )
            >= 1,
            "\n".join(line for line in text.splitlines() if "requests_total{" in line),
        )
        check(
            "L1-method-refused-counted",
            sample(text, "sovra_metric_labels_refused_total", metric="method") >= 1,
        )
        methods = set(re.findall(r'method="([^"]*)"', text))
        check("L1-method-closed", methods <= set(ot.HTTP_METHODS) | {"other"}, str(methods))
        # Not reachable on any non-loopback address of this host.
        for address in non_loopback_addresses():
            try:
                socket.create_connection((address, metrics_port), 2).close()
                check("L1-listener-loopback-only", False, f"reachable on {address}")
            except OSError:
                check("L1-listener-loopback-only", True)
        check("L1-metrics-no-canary", CANARY not in text)
        check(
            "L1-metrics-route-template",
            sample(
                text,
                "sovra_http_server_requests_total",
                method="GET",
                route="/api/v1/organizations/{organization_id}/projects",
                status_class="4xx",
            )
            >= 5,
            "\n".join(line for line in text.splitlines() if "requests_total{" in line),
        )
        check(
            "L1-metrics-unmatched",
            sample(
                text,
                "sovra_http_server_requests_total",
                method="POST",
                route="unmatched",
                status_class="4xx",
            )
            >= 1,
        )
        check("L1-metrics-no-raw-path", "no-such-route" not in text and "11111111" not in text)
        for reason in ("oversize", "malformed", "duplicate"):
            check(
                "L1-rejection-counted",
                sample(text, "sovra_traceparent_rejected_total", reason=reason) >= 1,
                reason,
            )
        check(
            "L1-exported-counted",
            sample(text, "sovra_trace_export_batches_total", outcome="exported") >= 1,
        )
        route_labels = set(re.findall(r'route="([^"]*)"', text))
        check(
            "L1-route-closed",
            all(r == "unmatched" or r.startswith("/") for r in route_labels),
            str(route_labels),
        )
        # The collector goes away: the next export is a counted failure, never "exported".
        receiver.close()
        exported_before = sample(
            scrape(metrics_port), "sovra_trace_export_batches_total", outcome="exported"
        )
        api.request("GET", protected)
        check(
            "L1-failure-visible",
            wait_for(
                lambda: sample(
                    scrape(metrics_port), "sovra_trace_export_batches_total", outcome="failed"
                )
                >= 1,
                20,
            ),
        )
        check(
            "L1-failure-not-exported",
            sample(scrape(metrics_port), "sovra_trace_export_batches_total", outcome="exported")
            == exported_before,
        )
    finally:
        output = api.stop()
        try:
            receiver.close()
        except Exception:
            pass
    check("L1-failure-logged", "trace export failed" in output, output[-800:])
    # The listener is gone with the app.
    try:
        scrape(metrics_port)
        check("L1-listener-stops", False, "still serving")
    except OSError:
        check("L1-listener-stops", True)


def check_start_refusals(tmp: Path) -> None:
    receiver_port = free_port()
    api = Api(
        api_env(
            SOVRA_PRIVATE_BOUNDARY=str(manifest(tmp / "refuse.yaml", None)),
            OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver_port}",
            SOVRA_METRICS_BIND=f"127.0.0.1:{free_port()}",
        )
    )
    code, output = api.exit_output()
    last = output.strip().splitlines()[-1] if output.strip() else ""
    check(
        "C2-live-refused",
        code not in (0, None)
        and "TelemetryEndpointNotPermittedError" in last
        and "the OTLP endpoint is not permitted by the private boundary" in last,
        output[-1500:],
    )
    check("C2-live-content-free", str(receiver_port) not in last, last)
    api = Api(api_env(SOVRA_METRICS_BIND=f"0.0.0.0:{free_port()}"))
    code, output = api.exit_output()
    check(
        "L2-bind-refused",
        code not in (0, None) and "MetricsBindRefusedError" in output,
        output[-1500:],
    )


def check_live_unbounded() -> None:
    receiver = Receiver()
    metrics_port = free_port()
    api = Api(
        api_env(
            OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{receiver.port}",
            SOVRA_METRICS_BIND=f"127.0.0.1:{metrics_port}",
        )
    )
    try:
        if not api.wait_ready():
            check("L2-start", False, api.exit_output(5)[1][-2000:])
            return
        api.request("GET", "/no-such-route", {"traceparent": f"00-{TRACE}-{SPAN}-01"})
        check(
            "L2-guard-export",
            wait_for(lambda: any(t == TRACE and p == SPAN for t, p, _s in receiver.spans())),
            str(receiver.spans()),
        )
        check(
            "L2-counted",
            sample(scrape(metrics_port), "sovra_trace_export_batches_total", outcome="exported")
            >= 1,
        )
    finally:
        api.stop()
        receiver.close()


# --- B1 -------------------------------------------------------------------------------------------

REPORTING = re.compile(r"report-to|report-uri|reporting-endpoints|\bnel\b", re.IGNORECASE)


def check_browser_reports_excluded() -> None:
    for rel in ("apps/web/csp.mjs", "apps/web/next.config.mjs", "apps/web/server/https.mjs"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//"))
        check("B1-no-reporting", REPORTING.search(code) is None, rel)
    # The policy the build serves, computed by the web app's own module.
    script = (
        "import('./apps/web/csp.mjs').then(m => { const fns = Object.values(m).filter(f => "
        "typeof f === 'function'); const out = []; for (const f of fns) { try { out.push(String("
        "f({NEXT_PUBLIC_API_BASE_URL: 'https://api.corp.internal'}))); } catch (e) {} } "
        "console.log(JSON.stringify(out)); })"
    )
    proc = subprocess.run(
        ["node", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    built = proc.stdout.strip()
    check("B1-policy-built", proc.returncode == 0 and "connect-src" in built, proc.stderr[-400:])
    check("B1-policy-no-reporting", REPORTING.search(built) is None, built[:300])


def main() -> int:
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        check_encoding()
        check_boundary_send(tmp)
        check_config(tmp)
        check_traceparent_parse()
        check_edges()
        check_in_process(tmp)
        check_live_boundary(tmp)
        check_start_refusals(tmp)
        check_live_unbounded()
        check_browser_reports_excluded()
    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) FAILED: {sorted(set(FAILURES))}")
        return 1
    print(f"\nall {CRITERION} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
