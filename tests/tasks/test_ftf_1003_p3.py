#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,union-attr"
# ruff: noqa: E501
"""FTF-1003-P3 -- Section 36 serving bounds and the controller's content-free evidence.

1. Waiting-queue bound: the compiler emits the pinned engine's own admission flags
   (`--max-num-queued-reqs`, required; `--max-num-queued-tokens`, optional) -- the unit checks
   live in tests/tasks/test_ftf_1003_p1.py (boundaries, below-concurrency refusal, guard) and the
   pinned parser proves them in tests/integration/test_ftf_1003_p1_vllm_engine.py.
2. Evidence: every controller operation (start, status, observe_health, stop) emits one FTF-0903
   `span` and one `log`, and every lifecycle transition one `log`, through `emit_event` (closed
   schema, fail-closed) -- never a value, path, key, prompt or unmeasured count. The CLI writes
   them to stderr as JSON lines; stdout stays the typed answer.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
_spec = importlib.util.spec_from_file_location(
    "ftf1003p2_for_p3", ROOT / "tests/tasks/test_ftf_1003_p2.py"
)
assert _spec is not None and _spec.loader is not None
p2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf1003p2_for_p3"] = p2
_spec.loader.exec_module(p2)

from packages.security.content_free_telemetry import TelemetryEvent  # noqa: E402

# imported by name so the mutation gate judges these modules with this suite as well
from workers.deploy import __main__ as cli  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_front  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_health_checks as shc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import vllm_serving_controller as vc  # noqa: E402

p1 = p2.p1
mutant_exit = p2.mutant_exit
assert cli is p2.cli and vc is p2.vc and serving_front.ServingFront is vc.ServingFront
CID = "FTF-1003-P3"
FAILURES: list[str] = []


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if mutant_exit.mutant_run():
            # the mutation gate's marker (set only for a mutant run, never a baseline): the
            # first failed check already kills the mutant; stop here, ending every process this
            # proof started so none keeps the gate's output pipe open
            mutant_exit.end_mutant_run(f"FAIL [{CID}] {description}")
        print(f"FAIL [{CID}] {description}")


class Sink:
    def __init__(self) -> None:
        self.events: list[TelemetryEvent] = []

    def __call__(self, event: TelemetryEvent) -> None:
        check("every event is an FTF-0903 TelemetryEvent", type(event) is TelemetryEvent)
        self.events.append(event)

    def of(self, kind: str) -> list[dict[str, object]]:
        return [dict(e.fields) for e in self.events if e.kind == kind]

    def logs(self, code: str) -> list[dict[str, object]]:
        return [f for f in self.of("log") if f["message_code"] == code]

    def spans(self, name: str) -> list[dict[str, object]]:
        return [f for f in self.of("span") if f["name"] == name]

    def text(self) -> str:
        return json.dumps([{"kind": e.kind, **e.fields} for e in self.events], default=str)


class Ticks:
    """A timer that advances 0.25 s per read: every span's duration is exactly 250 ms."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        self.now += 0.25
        return self.now


def instrumented(case: Any) -> Sink:
    sink = Sink()
    case.controller._events = sink
    case.controller._timer = Ticks()
    return sink


def content_free(label: str, sink: Sink, fx: Any, case: Any) -> None:
    blob = sink.text()
    for secret_like in (
        case.secret.value,
        str(fx.root),
        fx.model_uri,
        "support-agent-v7",
        p1.SECRET_REF,
        f"127.0.0.1:{case.port}",
    ):
        check(
            f"{label}: no value, path, key or name in any event ({secret_like!r})",
            secret_like not in blob,
        )


@contextlib.contextmanager
def world() -> Iterator[tuple[Any, Any, Any]]:
    fx = p1.Fixture()
    try:
        with p2.sqlite_world() as (factory, _audit, gate):
            yield fx, gate, factory
    finally:
        fx.close()


def lifecycle_evidence() -> None:
    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory)
        sink = instrumented(case)
        thread = case.start_async("evidence")
        check("lifecycle: ready", case.wait_event("ready"))
        deployment_id = str(case.events[0]["deployment"]["id"])
        did = uuid.UUID(deployment_id)
        case.controller.status(p2.PROJECT, did)
        case.controller.observe_health(p2.PROJECT, did)
        # in-process: the controller's own stop request (stop() would SIGTERM this process,
        # which is the live controller here); stop() then answers from the closed record
        case.controller.request_stop()
        thread.join(20)
        stopped = case.controller.stop(p2.PROJECT, did, wait_s=10)
        check(f"lifecycle: stop terminated ({stopped.to_dict()})", stopped.status == "TERMINATED")
        for state, level in (
            ("deployment_starting", "info"),
            ("deployment_ready", "info"),
            ("deployment_terminated", "info"),
        ):
            logs = sink.logs(state)
            check(
                f"lifecycle: one {state} log bound to the deployment ({logs})",
                logs == [{"job_id": deployment_id, "level": level, "message_code": state}],
            )
        for operation, code in (
            ("status", "controller_ready"),
            ("observe_health", "health_live_200_ready_200"),
            ("start", "terminated"),
        ):
            spans = sink.spans(f"vllm_serving_{operation}")
            check(
                f"lifecycle: one ok {operation} span of 250 ms ({spans})",
                len(spans) == 1
                and spans[0]["status"] == "ok"
                # start's own reads bracket the other operations' reads of the shared timer
                and spans[0]["duration_ms"] == (250.0 if operation != "start" else 1250.0)
                and "error_code" not in spans[0],
            )
            logs = [f for f in sink.logs(code) if spans and f["request_id"] == spans[0]["span_id"]]
            check(
                f"lifecycle: {operation} log answers {code} with the span's request id ({logs})",
                len(logs) == 1
                and logs[0]["level"] == "info"
                and logs[0]["job_id"] == deployment_id
                and spans
                and logs[0]["request_id"] == spans[0]["span_id"],
            )
        stop_spans = sink.spans("vllm_serving_stop")
        check(
            f"lifecycle: the stop is timed and ok ({stop_spans})",
            len(stop_spans) == 1 and stop_spans[0]["status"] == "ok",
        )
        span_ids = [f["span_id"] for f in sink.of("span")]
        check("lifecycle: every span has its own request id", len(set(span_ids)) == len(span_ids))
        after = case.controller.observe_health(p2.PROJECT, did)
        check(
            f"lifecycle: a silent health endpoint is 'none', never a number ({after})",
            sink.logs("health_live_none_ready_none") != [],
        )
        content_free("lifecycle", sink, fx, case)


def start_bounded(
    case: Any, key: str, serving: dict[str, object] | None = None, timeout: float = 20.0
) -> Any:
    """`start` for an outcome that must come back at once (a refusal or a block). One that
    launches and supervises instead would block for good; it is stopped and reported HUNG after
    `timeout`, so the proof fails in seconds, not at the mutation gate's per-mutant limit."""
    import threading

    box: dict[str, Any] = {}
    thread = threading.Thread(
        target=lambda: box.update(result=case.start(key, serving)), daemon=True
    )
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        case.controller.request_stop()
        thread.join(30)
        return vc.ServingOutcome("HUNG", "start_did_not_return")
    return box["result"]


def refusal_evidence() -> None:
    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory)
        sink = instrumented(case)
        refused = start_bounded(case, "flagged", {**p2.SERVING, "host": "0.0.0.0"})
        check(f"refusal: refused ({refused.to_dict()})", refused.status == "REFUSED")
        spans = sink.spans("vllm_serving_start")
        check(
            f"refusal: error span carries the typed code ({spans})",
            len(spans) == 1
            and spans[0]["status"] == "error"
            and spans[0]["error_code"] == refused.code,
        )
        logs = sink.logs(refused.code)
        check(
            f"refusal: a warning log with no deployment ({logs})",
            len(logs) == 1 and logs[0]["level"] == "warning" and "job_id" not in logs[0],
        )
        missing = case.controller.status(p2.PROJECT, uuid.uuid4())
        check(
            "refusal: a missing deployment is a warning deployment_not_found",
            missing.code == "deployment_not_found"
            and sink.logs("deployment_not_found")[0]["level"] == "warning",
        )
        content_free("refusal", sink, fx, case)

    with world() as (fx, gate, factory):

        class NoSecret(p2.Secret):
            def resolve(self, reference: str) -> str:
                raise RuntimeError(reference)

        case = p2.Case(fx, gate, factory, secret=NoSecret())
        sink = instrumented(case)
        blocked = start_bounded(case, "blocked")
        logs = sink.logs("secret_unavailable")
        check(
            f"blocked: an error log secret_unavailable ({blocked.to_dict()} {logs})",
            blocked.status == "BLOCKED" and len(logs) == 1 and logs[0]["level"] == "error",
        )
        check("blocked: the reference is not in any event", p1.SECRET_REF not in sink.text())


def failure_evidence() -> None:
    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory, mode="exit")
        sink = instrumented(case)
        thread = case.start_async("exits")
        thread.join(30)
        result = case.result
        deployment_id = result.deployment.id
        failed = sink.logs("deployment_failed")
        check(
            f"failure: the failed transition is an error log for the deployment ({failed})",
            failed
            == [{"job_id": deployment_id, "level": "error", "message_code": "deployment_failed"}],
        )
        spans = sink.spans("vllm_serving_start")
        check(
            f"failure: the start span is an error engine_exited ({spans})",
            len(spans) == 1
            and spans[0]["status"] == "error"
            and spans[0]["error_code"] == "engine_exited",
        )
        content_free("failure", sink, fx, case)


def cli_evidence() -> None:
    with world() as (fx, gate, factory):
        gate.artifact.source_uri = fx.model_uri
        env = {
            "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
            "SOVRA_SERVING_PORT": str(p2.free_port()),
            "SOVRA_SERVING_HEALTH_PORT": str(p2.free_port()),
            "SOVRA_SERVING_ENGINE_PORT": str(p2.free_port()),
            "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
            "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
            "SOVRA_SERVING_RUN_DIR": str(fx.base),
            "SOVRA_SERVING_MIN_VRAM_GB": "8",
            "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
        }
        # FTF-0802-F1: the provider's kill-and-verify release reads recorded trainers; none here
        facts = p2.t803.FakeFacts()
        facts.trainer_list = []
        facts.due = False
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(
                [
                    "serving",
                    "status",
                    "--organization-id",
                    str(p2.ORG),
                    "--project-id",
                    str(p2.PROJECT),
                    "--deployment-id",
                    str(uuid.uuid4()),
                ],
                env,
                host=p2.t5.Host(),
                lease_store=p2.t803.FakeLeaseStore(),
                store=p2.MemoryStore(factory),
                secrets_source=p2.Secret(),
                object_store=p2.t5.Store(),
                termination_facts=facts,
            )
        answer = [json.loads(line) for line in out.getvalue().splitlines()]
        events = [json.loads(line) for line in err.getvalue().splitlines()]
        check(
            f"cli: stdout is only the typed answer ({rc} {answer})",
            rc == cli.EXIT_BLOCKED
            and answer
            == [{"code": "deployment_not_found", "provider": "local_nvidia", "status": "REFUSED"}],
        )
        check(
            f"cli: stderr carries the span and the log as JSON lines ({events})",
            [e["event"] for e in events] == ["span", "log"]
            and events[0]["name"] == "vllm_serving_status"
            and events[0]["error_code"] == "deployment_not_found"
            and events[1]["message_code"] == "deployment_not_found"
            and events[1]["request_id"] == events[0]["span_id"],
        )


# -- the bounded front (Control-plane ruling 2026-12-02, condition by condition) ----------------

KEY = "sk-test-key"


def raw(
    port: int,
    request: bytes,
    *,
    read: bool = True,
    timeout: float = 10.0,
    half_close: bool = False,
) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
        conn.sendall(request)
        if half_close:
            conn.shutdown(socket.SHUT_WR)  # the body ends here: the front reads EOF at once
        if not read:
            return b""
        chunks = []
        while True:
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


def call(
    port: int,
    method: str,
    path: str,
    body: object | None = None,
    *,
    auth: bool = True,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    data = b"" if body is None else json.dumps(body).encode()
    lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}"]
    if auth:
        lines.append(f"Authorization: Bearer {KEY}")
    if body is not None:
        lines += ["Content-Type: application/json", f"Content-Length: {len(data)}"]
    lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
    answer = raw(port, ("\r\n".join([*lines, "", ""])).encode() + data)
    head, _, payload = answer.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1]) if head.startswith(b"HTTP/") else 0
    return status, payload


def code(payload: bytes) -> str | None:
    try:
        return json.loads(payload)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None


def chat(**extra: object) -> dict[str, object]:
    return {"model": "support-agent-v7", "messages": [{"role": "user", "content": "hi"}], **extra}


@contextlib.contextmanager
def serving(**serving_over: object) -> Iterator[tuple[Any, Sink, Any]]:
    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory)
        sink = instrumented(case)
        thread = case.start_async("front-" + uuid.uuid4().hex[:8]) if not serving_over else None
        if serving_over:
            thread = __import__("threading").Thread(
                target=lambda: setattr(
                    case, "result", case.start("front-tuned", {**p2.SERVING, **serving_over})
                ),
                daemon=True,
            )
            thread.start()
        check("front: the deployment became ready through the front", case.wait_event("ready"))
        try:
            yield case, sink, fx
        finally:
            case.controller.request_stop()
            thread.join(30)


def engine_requests(case: Any) -> list[dict[str, Any]]:
    deployment = str(case.events[0]["deployment"]["id"])
    return list(case.record(deployment).get("requests", []))


def front_allow_list_and_bounds() -> None:
    with serving() as (case, sink, fx):
        port = case.port
        argv = case.record(str(case.events[0]["deployment"]["id"]))["argv"]
        check(
            f"front: the engine listens on loopback and the engine port only ({argv})",
            argv[argv.index("--host") + 1] == "127.0.0.1"
            and argv[argv.index("--port") + 1] == str(case.engine_port)
            and case.events[0]["deployment"]["endpoint"] == f"127.0.0.1:{port}",
        )
        before = len(engine_requests(case))
        for method, path, expected, want in (
            ("POST", "/v1/load_lora_adapter", 404, "path_not_allowed"),
            ("POST", "/v1/unload_lora_adapter", 404, "path_not_allowed"),
            ("GET", "/metrics", 404, "path_not_allowed"),
            ("GET", "/health", 404, "path_not_allowed"),
            ("GET", "/docs", 404, "path_not_allowed"),
            ("POST", "/tokenize", 404, "path_not_allowed"),
            ("POST", "/v1/completions", 404, "path_not_allowed"),
            ("POST", "/v1/responses", 404, "path_not_allowed"),
            ("POST", "/sleep", 404, "path_not_allowed"),
            ("POST", "/collective_rpc", 404, "path_not_allowed"),
            ("GET", "/v1/models?x=1", 404, "path_not_allowed"),
            ("GET", "/v1/models/", 404, "path_not_allowed"),
            ("GET", "/../v1/models", 404, "path_not_allowed"),
            ("DELETE", "/v1/models", 405, "method_not_allowed"),
            ("POST", "/v1/models", 405, "method_not_allowed"),
            ("GET", "/v1/chat/completions", 405, "method_not_allowed"),
            ("PUT", "/v1/chat/completions", 405, "method_not_allowed"),
            ("BREW", "/v1/chat/completions", 405, "method_not_allowed"),
            ("POST", "/health/ready", 405, "method_not_allowed"),
        ):
            status, payload = call(port, method, path, {} if method != "GET" else None)
            check(
                f"front: {method} {path} -> {expected} {want} ({status} {payload[:80]!r})",
                status == expected and code(payload) == want,
            )
        after = engine_requests(case)
        forwarded = [r for r in after[before:] if not r["path"].startswith("/health")]
        forwarded = [
            r for r in forwarded if r["path"] not in ("/v1/models", "/v1/chat/completions")
        ]
        check(f"front: no refused path reached the engine ({forwarded})", forwarded == [])
        check(
            "front: each refusal is a content-free warning event",
            len(sink.logs("path_not_allowed")) == 13
            and len(sink.logs("method_not_allowed")) == 6
            and all(f["level"] == "warning" for f in sink.logs("path_not_allowed")),
        )
        status, payload = call(port, "GET", "/health/ready", auth=False)
        check(
            f"front: /health/ready is the controller's own ({status} {payload!r})",
            status == 200
            and json.loads(payload)["deployment_id"] == case.events[0]["deployment"]["id"],
        )
        status, _ = call(port, "GET", "/health/live", auth=False)
        check("front: /health/live answers", status == 200)

        # authentication stays the engine's: no key -> the engine's 401, relayed
        status, _ = call(port, "GET", "/v1/models", auth=False)
        check(f"front: /v1/models without the key -> the engine's 401 ({status})", status == 401)
        status, payload = call(port, "GET", "/v1/models")
        check(
            f"front: /v1/models with the key ({status})",
            status == 200 and json.loads(payload)["data"][0]["id"] == "support-agent-v7",
        )

        # request bytes: refused before the body is read
        with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
            conn.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
                b"Content-Type: application/json\r\nContent-Length: 65537\r\n\r\n"
            )
            answer = conn.recv(65536)
        check(
            f"front: a body declared above the bound -> 413 before it is sent ({answer[:60]!r})",
            answer.startswith(b"HTTP/1.1 413") and b"request_too_large" in answer,
        )
        status, payload = call(port, "POST", "/v1/chat/completions", chat(pad="x" * 70000))
        check(f"front: an oversized body -> 413 ({status})", status == 413)
        # the bound is inclusive: a body of exactly the bound (65536 bytes) is relayed
        exact = chat(pad="x" * (65536 - len(json.dumps(chat(pad="")))))
        status, payload = call(port, "POST", "/v1/chat/completions", exact)
        check(
            f"front: a body of exactly the bound is relayed ({len(json.dumps(exact))} bytes, {status})",
            len(json.dumps(exact)) == 65536 and status == 200,
        )
        answer = raw(
            port,
            b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
            b"2\r\n{}\r\n0\r\n\r\n",
        )
        check(
            "front: a chunked body -> 411",
            answer.startswith(b"HTTP/1.1 411") and b"content_length_required" in answer,
        )
        answer = raw(port, b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n\r\n")
        check("front: no Content-Length -> 411", answer.startswith(b"HTTP/1.1 411"))
        for body, want in (
            (b"not json", "request_not_json"),
            (b"[1]", "request_not_an_object"),
        ):
            answer = raw(
                port,
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body,
            )
            check(
                f"front: {body!r} -> 400 {want}",
                answer.startswith(b"HTTP/1.1 400") and want.encode() in answer,
            )
        answer = raw(
            port,
            b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 50\r\n\r\n{}",
            timeout=15,
            # the client ends its side: a short body is answered at once (the read-deadline
            # path is its own proof, "a slow body: closed by the request deadline")
            half_close=True,
        )
        check(
            f"front: a short body -> 400 request_incomplete ({answer[:40]!r})",
            b"request_incomplete" in answer,
        )

        # output tokens
        for extra, want in (
            ({"max_tokens": 513}, "output_tokens_above_cap"),
            ({"max_completion_tokens": 1000}, "output_tokens_above_cap"),
            ({"max_tokens": 10, "max_completion_tokens": 513}, "output_tokens_above_cap"),
            ({"max_tokens": 0}, "output_tokens_invalid"),
            ({"max_tokens": "5"}, "output_tokens_invalid"),
            ({"max_tokens": True}, "output_tokens_invalid"),
            ({"max_tokens": 5.0}, "output_tokens_invalid"),
            ({"max_tokens": None}, "output_tokens_invalid"),
        ):
            status, payload = call(port, "POST", "/v1/chat/completions", chat(**extra))
            check(
                f"front: {extra} -> 400 {want} ({status} {payload!r})",
                status == 400 and code(payload) == want,
            )
        mark = len(engine_requests(case))
        status, _ = call(port, "POST", "/v1/chat/completions", chat(user="absent"))
        status2, _ = call(port, "POST", "/v1/chat/completions", chat(user="given", max_tokens=512))
        relayed = [r for r in engine_requests(case)[mark:] if "user" in r.get("body", {})]
        check(
            f"front: the cap is injected when absent and a value at the cap passes ({relayed})",
            status == status2 == 200
            and [(r["body"]["user"], r["body"]["max_tokens"]) for r in relayed]
            == [("absent", 512), ("given", 512)]
            and all(r["auth"] for r in relayed),
        )
        status, _ = call(port, "POST", "/v1/chat/completions", chat(), auth=False)
        check(f"front: chat without the key -> the engine's 401 ({status})", status == 401)

        # streaming: relayed as it arrives, never buffered whole
        with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
            body = json.dumps(chat(stream=True, stand_in={"chunks": 20, "delay": 0.1})).encode()
            began = time.monotonic()
            conn.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
                + KEY.encode()
                + b"\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            first = b""
            while b"data:" not in first:
                piece = conn.recv(65536)
                if not piece:  # closed before any data: the check below fails, never a spin
                    break
                first += piece
            first_at = time.monotonic() - began
            rest = b""
            while chunk := conn.recv(65536):
                rest += chunk
            total = time.monotonic() - began
        check(
            f"front: the first streamed chunk arrives before the stream ends ({first_at:.2f}s of {total:.2f}s)",
            first_at < 1.0 and total > 1.5 and (first + rest).count(b"data:") == 20,
        )

        check(
            f"front: a complete answer is never logged as a disconnect ({sink.logs('client_disconnected')})",
            sink.logs("client_disconnected") == [],
        )

        # client disconnect closes the upstream at once
        disconnects: tuple[tuple[str, dict[str, object]], ...] = (
            ("while streaming", {"stream": True, "stand_in": {"chunks": 200, "delay": 0.05}}),
            ("while the engine holds", {"stand_in": {"hold": 5}}),
        )
        for label, held in disconnects:
            mark = len(engine_requests(case))
            conn = socket.create_connection(("127.0.0.1", port), timeout=10)
            body = json.dumps(chat(**held)).encode()
            conn.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
                + KEY.encode()
                + b"\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            time.sleep(0.4)
            conn.close()
            aborted = None
            for _ in range(100):
                entries = [
                    r for r in engine_requests(case)[mark:] if "stand_in" in r.get("body", {})
                ]
                if entries and "aborted" in entries[-1]:
                    aborted = entries[-1]
                    break
                time.sleep(0.05)
            check(
                f"front: client closed {label} -> the engine saw its connection close ({aborted})",
                aborted is not None and aborted["aborted"] is True and aborted.get("sent", 0) < 200,
            )
        check(
            f"front: exactly the two disconnects are logged ({sink.logs('client_disconnected')})",
            len(sink.logs("client_disconnected")) == 2,
        )
        content_free("front", sink, fx, case)


def admitted(action: Any) -> tuple[Any, Any, float]:
    """Run a request until the front admits it: with one relay slot, the controller's own
    readiness probe (which goes through the front) can hold the slot for an instant."""
    for _ in range(40):
        began = time.monotonic()
        first, second = action()
        busy = (first == 503 and code(second) == "front_queue_full") or (
            isinstance(first, bytes) and b"front_queue_full" in first
        )
        if not busy:
            return first, second, time.monotonic() - began
        time.sleep(0.05)
    return first, second, time.monotonic() - began


def front_deadline_and_capacity() -> None:
    with serving(max_response_s=1, max_num_seqs=1, max_num_queued_reqs=1) as (case, sink, _fx):
        port = case.port
        status, payload, took = admitted(
            lambda: call(port, "POST", "/v1/chat/completions", chat(stand_in={"hold": 4}))
        )
        check(
            f"front: past the deadline with nothing relayed -> 504 ({status} {payload!r} {took:.2f}s)",
            status == 504 and code(payload) == "response_deadline_exceeded" and took < 2.5,
        )
        streamed = json.dumps(chat(stream=True, stand_in={"chunks": 100, "delay": 0.1}))
        answer, _unused, took = admitted(
            lambda: (
                raw(
                    port,
                    (
                        "POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer "
                        + KEY
                        + "\r\nContent-Length: "
                    ).encode()
                    + str(
                        len(json.dumps(chat(stream=True, stand_in={"chunks": 100, "delay": 0.1})))
                    ).encode()
                    + b"\r\n\r\n"
                    + streamed.encode(),
                ),
                None,
            )
        )
        check(
            f"front: a stream past the deadline is cut, both sides closed ({took:.2f}s, {answer.count(b'data:')} chunks)",
            took < 2.5 and 0 < answer.count(b"data:") < 100,
        )
        check("front: deadline events", len(sink.logs("response_deadline_exceeded")) == 2)

        # one relay slot (max_num_queued_reqs = 1): a second request while one is held -> 503.
        # No fixed sleep: the held request is admitted with retries (the readiness probe can hold
        # the slot for an instant) and the second is sent until it meets the held slot.
        outcome: dict[str, Any] = {}
        held = __import__("threading").Thread(
            target=lambda: outcome.update(
                held=admitted(
                    lambda: call(port, "POST", "/v1/chat/completions", chat(stand_in={"hold": 3}))
                )
            ),
            daemon=True,
        )
        held.start()
        status, payload = None, None
        stop_at = time.monotonic() + 2.5
        while time.monotonic() < stop_at:
            status, payload = call(port, "POST", "/v1/chat/completions", chat())
            if status == 503:
                break
            time.sleep(0.02)
        check(
            f"front: past the relay bound -> 503 front_queue_full ({status} {payload!r})",
            status == 503 and code(payload) == "front_queue_full",
        )
        held.join(10)
        # admitted, held the slot past this fixture's 1 s deadline, then answered 504 (not 503)
        held_status, held_payload, _took = outcome.get("held", (None, None, 0.0))
        check(
            f"front: the held request was admitted and held the slot ({held_status} {held_payload!r})",
            held_status == 504 and code(held_payload) == "response_deadline_exceeded",
        )
        # the held request's 504 reaches its client just before the relay's slot is released:
        # admitted() retries a front_queue_full for that instant, then the slot must serve
        status, _, _ = admitted(lambda: call(port, "POST", "/v1/chat/completions", chat()))
        check(f"front: the slot is free again ({status})", status == 200)

        # thread bound: 1 relay + HEALTH_SLOTS connections; the next is answered and closed.
        # Hold 5 connections the front ACCEPTED: one opened while the controller's own probe
        # held a slot is answered (503) at once and does not count. The wait per connection is
        # short -- this fixture's 1 s deadline closes idle connections.
        idle: list[socket.socket] = []
        for _ in range(40):
            if len(idle) == 5:
                break
            conn = socket.create_connection(("127.0.0.1", port), timeout=5)
            conn.settimeout(0.03)
            try:
                conn.recv(65536)  # any answer (or a close) means it was refused
                refused = True
            except TimeoutError:
                refused = False
            if refused:
                conn.close()
                time.sleep(0.02)
            else:
                idle.append(conn)
        check(f"front: 5 idle connections held ({len(idle)})", len(idle) == 5)
        try:
            answer = raw(port, b"GET /health/live HTTP/1.1\r\nHost: x\r\n\r\n")
            check(
                f"front: past every thread slot -> 503 front_saturated ({answer[:60]!r})",
                answer.startswith(b"HTTP/1.1 503") and b"front_saturated" in answer,
            )
        finally:
            for conn in idle:
                conn.close()
        time.sleep(0.3)
        status, _ = call(port, "GET", "/health/live", auth=False)
        check(f"front: slots come back when idle connections close ({status})", status == 200)


class Upstream:
    """A loopback listener standing where the engine would: it counts connection attempts and
    either closes each at once or answers each with one fixed response."""

    def __init__(self, answer: bytes | None = None) -> None:
        import threading

        self.accepted = 0
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.answer = answer

        def serve() -> None:
            while True:
                try:
                    conn, _ = self.listener.accept()
                except OSError:
                    return
                self.accepted += 1
                with conn:
                    if self.answer is not None:
                        conn.recv(65536)
                        conn.sendall(self.answer)

        threading.Thread(target=serve, daemon=True).start()

    def close(self) -> None:
        self.listener.close()


def standalone(
    engine_port: int, *, max_response_s: float = 1.0
) -> tuple[Any, list[tuple[str, str]], int]:
    events: list[tuple[str, str]] = []
    port = p2.free_port()
    front = serving_front.ServingFront(
        bind_host="127.0.0.1",
        port=port,
        engine_port=engine_port,
        limits=serving_front.FrontLimits(65536, 512, max_response_s, 2),
        health=lambda which: (200, b'{"status": "ok"}'),
        event=lambda level, c: events.append((level, c)),
    )
    front.start()
    return front, events, port


class ScriptedUpstream:
    """A loopback engine that answers one request with timed parts, then holds the connection
    open for `hold_s` before closing it."""

    def __init__(self, parts: list[tuple[float, bytes]], hold_s: float) -> None:
        import threading

        self.received = b""
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]

        def serve() -> None:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                self.received = conn.recv(65536)
                for delay, data in parts:
                    time.sleep(delay)
                    conn.sendall(data)
                time.sleep(hold_s)

        threading.Thread(target=serve, daemon=True).start()

    def close(self) -> None:
        self.listener.close()


def health_checks_through_front() -> None:
    """FTF-1005 on P3: the default probe sends the engine's native health route and the
    discrimination request to the engine's loopback address, and the API, key check and
    inference through the serving address (the bounded front, which never forwards /health)."""
    from workers.deploy.adapters.vllm_adapter import serving_health_checks as shc

    calls: list[tuple[str, str]] = []
    completion = {
        "model": "m",
        "choices": [{"message": {"role": "assistant"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1},
    }

    def http(method: str, url: str, headers: Any = None, body: Any = None) -> tuple[int, bytes]:
        host, _, path = url.removeprefix("http://").partition("/")
        calls.append((host, "/" + path))
        if host.startswith("127.0.0.1:"):  # an engine (loopback)
            return (200, b"") if path == "health" else (404, b"")
        if path == "v1/models":
            return (200, b'{"data": [{"id": "m"}]}') if headers else (401, b"")
        if path == "v1/chat/completions":
            return 200, json.dumps(completion).encode()
        return 404, b""

    result = shc.ServingHealthChecks(http=http).probe("10.0.0.9:1", "m", "k", engine="127.0.0.1:2")
    engine_paths = [path for host, path in calls if host == "127.0.0.1:2"]
    front_paths = [path for host, path in calls if host == "10.0.0.9:1"]
    check(
        f"ready with native health and discrimination on the engine, the rest through the front ({result} {calls})",
        result.ready
        and len(engine_paths) == 2
        and engine_paths[0] == "/health"
        and engine_paths[1].startswith("/health-")
        and front_paths == ["/v1/models", "/v1/models", "/v1/chat/completions"],
    )
    # discrimination is cached per engine address, not per serving address: a different engine
    # behind the same front is discriminated again; the same engine is not
    probe = shc.ServingHealthChecks(http=http)
    for engine in ("127.0.0.1:2", "127.0.0.1:2", "127.0.0.1:3"):
        probe.probe("10.0.0.9:1", "m", "k", engine=engine)
    calls.clear()
    probe.probe("10.0.0.9:1", "m", "k", engine="127.0.0.1:4")
    again = [path for _, path in calls if path.startswith("/health-")]
    calls.clear()
    probe.probe("10.0.0.9:1", "m", "k", engine="127.0.0.1:2")
    cached = [path for _, path in calls if path.startswith("/health-")]
    check(
        f"discrimination keyed by the engine address ({again} {cached})",
        len(again) == 1 and cached == [],
    )


def deadline_edge() -> None:
    """The relay ends AT its deadline, not only after it: with a clock that reads exactly the
    deadline (and stays there), nothing relayed yet -> the typed 504 at once, never a spin."""
    import threading

    events: list[tuple[str, str]] = []
    front = serving_front.ServingFront(
        bind_host="127.0.0.1",
        port=0,
        engine_port=1,
        limits=serving_front.FrontLimits(65536, 512, 1.0, 1),
        health=lambda which: (200, b"{}"),
        event=lambda level, c: events.append((level, c)),
        clock=lambda: 100.0,
    )
    client, client_peer = socket.socketpair()
    upstream, upstream_peer = socket.socketpair()
    try:
        pump = threading.Thread(target=front._pump, args=(client, upstream, 100.0), daemon=True)
        pump.start()
        pump.join(2.0)
        client_peer.settimeout(1.0)
        try:
            answer = client_peer.recv(65536)
        except OSError:
            answer = b""
        check(
            f"relay at exactly its deadline: 504 at once, never a spin ({pump.is_alive()} {answer[:40]!r})",
            not pump.is_alive()
            and answer.startswith(b"HTTP/1.1 504")
            and ("warning", "response_deadline_exceeded") in events,
        )
    finally:
        for sock in (client, client_peer, upstream, upstream_peer):
            sock.close()


def live_not_ready(controller: Any) -> None:
    """Supervision of a running engine that is live but not ready (the deployment id is fixed)."""
    running = type("Running", (), {"poll": lambda self: None, "pid": 1})()
    row = type("Row", (), {"id": "dep-live-not-ready"})()
    controller._supervision = vc._Supervision(
        row,
        running,
        1,
        p2.compute_lease(),
        last_ready_at=10.0,
        ready=False,
    )


def health_answer_split() -> None:
    """The front's /health/live and /health/ready are the controller's two separate answers: an
    engine that is live but not ready is 200 live and 503 ready (never one for the other)."""
    controller = vc.ServingController(
        organization_id=p2.ORG,
        settings=vc.ServingSettings(
            "127.0.0.1", 1, 2, 3, p1.SECRET_REF, (Path("/srv"),), Path("/run"), 1
        ),
        store=None,  # type: ignore[arg-type]
        secrets_source=p2.Secret(),
        provider=None,  # type: ignore[arg-type]
        clock=lambda: 10.0,
    )
    live_not_ready(controller)
    live, ready = controller._health_answer("live"), controller._health_answer("ready")
    check(
        f"live but not ready: /health/live 200, /health/ready 503 ({live[0]} {ready[0]})",
        live[0] == 200 and ready[0] == 503 and b'"unavailable"' in ready[1],
    )
    # only the exact route name selects liveness (the front passes "live" / "ready" verbatim)
    near = [controller._health_answer(which)[0] for which in ("LIVE", " live", "live ")]
    check(f"only the exact name 'live' selects liveness ({near})", near == [503, 503, 503])
    # the same split through the FRONT's own port: the front maps each route to its own answer
    port = p2.free_port()
    front = serving_front.ServingFront(
        bind_host="127.0.0.1",
        port=port,
        engine_port=p2.free_port(),
        limits=serving_front.FrontLimits(65536, 512, 1.0, 2),
        health=controller._health_answer,
        event=lambda level, c: None,
    )
    front.start()
    try:
        live_front = call(port, "GET", "/health/live", auth=False)
        ready_front = call(port, "GET", "/health/ready", auth=False)
    finally:
        front.close()
    bodies = [json.loads(answer[1] or b"{}") for answer in (live_front, ready_front)]
    check(
        f"through the front's port: /health/live 200, /health/ready 503 ({live_front} {ready_front})",
        (live_front[0], ready_front[0]) == (200, 503)
        and [b.get("deployment_id") for b in bodies] == ["dep-live-not-ready"] * 2
        and [b.get("status") for b in bodies] == ["ok", "unavailable"],
    )
    controller._supervision.ready = True
    both = controller._health_answer("live")[0], controller._health_answer("ready")[0]
    check(f"live and ready: both 200 ({both})", both == (200, 200))


def recorded_rows(factory: Any) -> int:
    from sqlalchemy import text

    with factory() as session:
        return int(session.execute(text("SELECT count(*) FROM serving_deployments")).scalar())


def start_help() -> None:
    """`serving start --help`, where an operator reads how to start serving, carries the
    ruling's two operator-facing sentences."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            cli.main(["serving", "start", "--help"], {})
        except SystemExit:
            pass
    text = " ".join(out.getvalue().split())
    check(
        f"cli: serving start --help tells the operator to restrict ingress and where the bounds hold ({text[:160]!r})",
        "Restrict ingress to the serving address to your declared clients with a network policy"
        in text
        and "hold at the serving address only: a local process on the host that holds the key "
        "can reach the engine directly on loopback"
        in text,
    )


def ftf_1005_row_helper() -> None:
    """The real-GPU proof's FTF-1005 assertion can fail: a cached or failed inference, a native
    health that does not discriminate (the step missing), or an unsafe engine are each problems."""
    steps = tuple((step, 1) for step in shc.PROBE_STEPS)
    good = shc.HealthReport(True, True, "ready", False, steps)
    bad = {
        "cached inference": shc.HealthReport(True, False, "inference_probe_cached", False, steps),
        "failed inference": shc.HealthReport(True, False, "inference_probe_failed", False, steps),
        "not discriminating": shc.HealthReport(
            True, False, "native_health_not_discriminating", False, steps[:-1]
        ),
        "no discrimination step": shc.HealthReport(True, True, "ready", False, steps[:-1]),
        "no inference step": shc.HealthReport(
            True, True, "ready", False, tuple(s for s in steps if s[0] != "inference_smoke")
        ),
        "ready but a non-ready code": shc.HealthReport(
            True, True, "inference_probe_cached", False, steps
        ),
        "unsafe": shc.HealthReport(True, True, "ready", True, steps),
        "not live": shc.HealthReport(False, True, "ready", False, steps),
    }
    found = {name: p2.harness.ftf_1005_problems(report) for name, report in bad.items()}
    check(
        f"FTF-1005 row helper: a sound round passes, each fault is a problem ({found})",
        p2.harness.ftf_1005_problems(good) == [] and all(found.values()),
    )


def serving_port_held() -> None:
    """The serving (front) port is taken: REFUSED serving_port_unavailable before anything is
    leased, recorded, launched or announced; through the real CLI the answer is exit 3."""
    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory)
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", case.port))
        blocker.listen(1)
        try:
            result = start_bounded(case, "front-port-taken")
        finally:
            blocker.close()
        check(
            f"serving port taken: REFUSED serving_port_unavailable ({result.to_dict()})",
            result.status == "REFUSED" and result.code == "serving_port_unavailable",
        )
        check(
            "serving port taken: no lease, no record, no event, no process",
            case.leases.calls == []
            and case.events == []
            and recorded_rows(factory) == 0
            and not any(case.run_dir.iterdir()),
        )

    with world() as (fx, gate, factory):
        gate.artifact.source_uri = fx.model_uri
        gate.version.weights_digest = fx.artifact.registry_weights_digest
        port = p2.free_port()
        run_dir = fx.base / f"cli-{uuid.uuid4().hex[:6]}"
        run_dir.mkdir()
        env = {
            "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
            "SOVRA_SERVING_PORT": str(port),
            "SOVRA_SERVING_HEALTH_PORT": str(p2.free_port()),
            "SOVRA_SERVING_ENGINE_PORT": str(p2.free_port()),
            "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
            "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
            "SOVRA_SERVING_RUN_DIR": str(run_dir),
            "SOVRA_SERVING_MIN_VRAM_GB": "8",
            "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
        }
        config = fx.base / "serving-port-held.json"
        config.write_text(json.dumps(p2.SERVING))
        base_host = p2.t5.Host()
        base_host.work_dirs.add(os.path.realpath(run_dir))
        base_host.existing.add(os.path.realpath(run_dir))
        leases = p2.t803.FakeLeaseStore()
        facts = p2.t803.FakeFacts()
        facts.trainer_list = []
        facts.due = False
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(
                    [
                        "serving",
                        "start",
                        "--organization-id",
                        str(p2.ORG),
                        "--project-id",
                        str(p2.PROJECT),
                        "--model-version-id",
                        str(p2.VERSION),
                        "--deployment-key",
                        "cli-front-port-taken",
                        "--config",
                        str(config),
                    ],
                    env,
                    host=p2.harness.ServingHost(base_host, run_dir),
                    lease_store=leases,
                    termination_facts=facts,
                    store=p2.MemoryStore(factory),
                    secrets_source=p2.Secret(),
                    object_store=p2.t5.Store(),
                    controller_options={
                        "engine_command": [sys.executable, "-c", "raise SystemExit(9)"],
                        "validate": lambda compiled: None,
                    },
                )
        finally:
            blocker.close()
        answer = [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]
        check(
            f"cli: serving port taken -> exit 3, REFUSED serving_port_unavailable ({rc} {answer})",
            rc == cli.EXIT_BLOCKED == 3
            and answer
            == [
                {
                    "code": "serving_port_unavailable",
                    "provider": "local_nvidia",
                    "status": "REFUSED",
                }
            ]
            and leases.calls == []
            and recorded_rows(factory) == 0,
        )


def front_wiring() -> None:
    """The front's in-flight cap is the compiled max_num_queued_reqs (not max_num_seqs), and a
    serving address other than 127.0.0.1 leaves the engine on the literal loopback."""
    from unittest import mock

    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory)
        # 127.0.0.2 is loopback on Linux: the front and health answer there, the engine never
        case.controller._settings = __import__("dataclasses").replace(
            case.settings, bind_host="127.0.0.2"
        )
        caps: list[int] = []
        healths: list[Any] = []
        real = vc.ServingFront

        def spy(**kwargs: Any) -> Any:
            caps.append(kwargs["limits"].max_in_flight)
            healths.append(kwargs["health"])
            return real(**kwargs)

        with mock.patch.object(vc, "ServingFront", spy):
            thread = case.start_async("front-wiring")
            ready = case.wait_event("ready")
            deployment = str(case.events[0]["deployment"]["id"]) if case.events else ""
            argv = case.record(deployment).get("argv", []) if deployment else []
            # FTF-1005's row helper on a sound engine (the stand-in, through the front): it holds
            report = shc.ServingHealthChecks().check(
                f"127.0.0.2:{case.port}",
                str(p2.SERVING["served_model_name"]),
                p2.Secret().resolve(p1.SECRET_REF),
                engine=f"127.0.0.1:{case.engine_port}",
            )
            case.controller.request_stop()
            thread.join(30)
        check(
            f"front: the in-flight cap is max_num_queued_reqs, not max_num_seqs ({caps})",
            ready
            and caps == [p2.SERVING["max_num_queued_reqs"]]
            and p2.SERVING["max_num_queued_reqs"] != p2.SERVING["max_num_seqs"],
        )
        check(
            f"FTF-1005 row helper: a fresh round on a sound engine holds ({report.to_dict()})",
            p2.harness.ftf_1005_problems(report) == [],
        )
        # the controller's own wiring of the front's health answer: live and ready stay apart
        live_not_ready(case.controller)
        answers = [healths[0](which)[0] for which in ("live", "ready")] if healths else []
        check(
            f"the controller wires the front's health per route: live 200, ready 503 ({answers})",
            answers == [200, 503],
        )
        host = argv[argv.index("--host") + 1] if "--host" in argv else None
        check(
            f"a serving address of 127.0.0.2 keeps the engine on 127.0.0.1 ({host})",
            ready and host == "127.0.0.1" == vc.ENGINE_HOST,
        )


def relay_target_proof() -> None:
    """Control plane's conditions for the H027 sweep exclusion of the front's relay: (1) its
    destination is the controller's own engine, never taken from the request, a header or the
    answer; (2) a target that is not a literal loopback address is refused before any socket;
    (3) only what the engine needs is forwarded, and nothing in the engine's answer routes."""
    from unittest import mock

    real = socket.create_connection
    targets: list[object] = []
    connect_timeouts: list[object] = []
    fronts: set[int] = set()

    def spy(address: Any, *args: Any, **kwargs: Any) -> socket.socket:
        # the test client also connects through socket.create_connection: only the front's own
        # outbound connections (anything but a connection to the front) are its relay targets
        if not (isinstance(address, tuple) and address[1] in fronts):
            targets.append(address)
            connect_timeouts.append(kwargs.get("timeout", args[0] if args else None))
        return real(address, *args, **kwargs)

    held = ScriptedUpstream(
        [(0.0, b"HTTP/1.1 307 Temporary Redirect\r\nLocation: http://10.0.0.5:80/x\r\n"
               b"Content-Length: 0\r\n\r\n")],
        hold_s=0.5,
    )  # fmt: skip
    front, events, port = standalone(held.port, max_response_s=3.0)
    fronts.add(port)
    try:
        hostile = {
            "X-Forwarded-Host": "10.0.0.5",
            "Forwarded": "host=10.0.0.5",
            "Cookie": "session=abc",
            "Proxy-Authorization": "Basic eA==",
            "X-Api-Key": "other",
        }
        with mock.patch.object(serving_front.socket, "create_connection", spy):
            status, _payload = call(port, "POST", "/v1/chat/completions", chat(), headers=hostile)
        time.sleep(0.2)
        check(
            f"(1) the relay connects only to the engine's loopback address, whatever the request says ({targets})",
            targets == [("127.0.0.1", held.port)],
        )
        forwarded = held.received.split(b"\r\n\r\n", 1)[0].split(b"\r\n")[1:]
        names = sorted(line.split(b":", 1)[0].lower() for line in forwarded)
        check(
            f"(3) only Host, Authorization, Content-Type, Content-Length and Connection reach the engine ({names})",
            names == [b"authorization", b"connection", b"content-length", b"content-type", b"host"]
            and f"Host: 127.0.0.1:{held.port}".encode() in forwarded,
        )
        check(
            f"(3) an engine redirect is relayed as-is and never followed ({status}, {len(targets)} connect)",
            status == 307 and len(targets) == 1,
        )
        # the engine connect is bounded by what is left of the request's deadline (3 s here)
        check(
            f"the engine connect is bounded by the remaining deadline ({connect_timeouts})",
            len(connect_timeouts) == 1
            and isinstance(connect_timeouts[0], float)
            and 0 < connect_timeouts[0] <= 3.0,
        )
    finally:
        front.close()
        held.close()

    # (2) the target is checked before any socket: at construction and again per request
    for host in ("10.0.0.5", "localhost", "0.0.0.0", "::ffff:127.0.0.1", "127.0.0.1 "):
        with mock.patch.object(serving_front, "ENGINE_HOST", host):
            try:
                standalone(1)
                refused = False
            except ValueError as exc:
                refused = str(exc) == "engine_target_not_loopback"
        check(f"(2) a front for engine host {host!r} is refused at construction", refused)
    for engine_port in (True, 0, 65536, "8000"):
        try:
            serving_front.ServingFront(
                bind_host="127.0.0.1",
                port=0,
                engine_port=engine_port,  # type: ignore[arg-type]
                limits=serving_front.FrontLimits(65536, 512, 1.0, 1),
                health=lambda which: (200, b"{}"),
                event=lambda level, c: None,
            )
            refused = False
        except ValueError:
            refused = True
        check(f"(2) engine port {engine_port!r} is refused at construction", refused)
    check(
        "(2) literal loopback is accepted (127.0.0.0/8, ::1)",
        serving_front.loopback_target("127.0.0.1", 8000)
        and serving_front.loopback_target("127.1.2.3", 8000)
        and serving_front.loopback_target("::1", 8000),
    )
    front, events, port = standalone(9)
    fronts.add(port)
    targets.clear()
    try:
        with (
            mock.patch.object(serving_front, "ENGINE_HOST", "10.0.0.5"),
            mock.patch.object(serving_front.socket, "create_connection", spy),
        ):
            status, payload = call(port, "POST", "/v1/chat/completions", chat())
        check(
            f"(2) a changed target on a running front: typed 500, no socket ({status} {code(payload)} {targets})",
            status == 500 and code(payload) == "engine_target_not_loopback" and targets == [],
        )
    finally:
        front.close()


def controller_never_writes_front_port() -> None:
    """The H027 sweep's relay exclusion pins the port's single store inside serving_front.py; the
    module that builds the front (the controller) never writes the front's engine port after
    construction -- by attribute, by name or by keyword: it reaches the front only as its
    constructor argument."""
    import ast

    def writes(source: str) -> list[str]:
        return [
            ast.unparse(node)
            for node in ast.walk(ast.parse(source))
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "_engine_port"
                and isinstance(node.ctx, ast.Store | ast.Del)
            )
            or (isinstance(node, ast.Constant) and node.value == "_engine_port")
            or (isinstance(node, ast.keyword) and node.arg == "_engine_port")
        ]

    source = Path(vc.__file__).read_text(encoding="utf-8")
    check(
        f"the controller never writes the front's engine port ({writes(source)})",
        writes(source) == []
        and writes(source + "\nfront._engine_port = 8001\n") != []
        and writes(source + "\nsetattr(front, '_engine_port', 1)\n") != []
        and writes(source + "\nfront.__dict__.update(_engine_port=1)\n") != [],
    )


def listeners_close_promptly() -> None:
    """The front and the controller's health endpoint poll their listeners every 0.05 s, so
    closing either returns within one short poll (socketserver's default is 0.5 s)."""
    import socketserver
    from unittest import mock

    original = socketserver.BaseServer.serve_forever
    polls: list[tuple[str, float]] = []

    def recording(server: Any, poll_interval: float = 0.5) -> None:
        polls.append((type(server).__name__, poll_interval))
        original(server, poll_interval)

    with mock.patch.object(socketserver.BaseServer, "serve_forever", recording):
        front, _events, _port = standalone(p2.free_port())
        started = p2.eventually(lambda: any(kind == "_Server" for kind, _ in polls), timeout=2.0)
        check("the front's listener loop started", started)
        if started:
            front.close()
        else:  # shutdown() would wait for a loop that never ran: release the socket only
            front._server.server_close()
        with world() as (fx, gate, factory):
            case = p2.Case(fx, gate, factory)
            health = case.controller._serve_health()
            health.shutdown()
            health.server_close()
    check(
        f"the front and the health endpoint poll every 0.05 s ({polls})",
        sorted(interval for _, interval in polls) == [0.05, 0.05],
    )


def answer_tracking() -> None:
    """P3 review round 5: `_Answer` knows a Content-Length answer complete exactly at its last
    byte -- not one byte early (a last byte arriving alone), never from body bytes that look like a
    head, and never for a head longer than the bound it looks in (relayed to the close instead)."""
    body = b'{"ok": true}'
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()
    answer = serving_front._Answer()
    early = answer.complete_after(head + body[:-1])
    check(
        f"one byte short of the declared length: not complete ({early})",
        early is False and answer.complete_after(body[-1:]) is True,
    )
    # a body that contains a blank line (and a header-like line) does not reset the length
    body2 = b"ab\r\n\r\nContent-Length: 0\r\n\r\nxyz-tail"
    head2 = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body2)}\r\n\r\n".encode()
    answer = serving_front._Answer()
    parts = [head2, body2[:8], body2[8:-1], body2[-1:]]
    seen = [answer.complete_after(part) for part in parts]
    check(
        f"body bytes that look like a head never re-read as one ({seen})",
        seen == [False, False, False, True],
    )
    # a head longer than the bound is never parsed: relayed to the engine's close
    answer = serving_front._Answer()
    padding = b"X-Pad: " + b"p" * serving_front._CHUNK + b"\r\n"
    seen = [
        answer.complete_after(b"HTTP/1.1 200 OK\r\n" + padding),
        answer.complete_after(b"Content-Length: 1\r\n\r\nz"),
    ]
    check(f"a head beyond the bound is never taken as complete ({seen})", seen == [False, False])

    # end to end: the last body byte arrives alone 0.2 s later; the client gets every byte
    held = ScriptedUpstream([(0.0, head + body[:-1]), (0.2, body[-1:])], hold_s=4.0)
    front, events, port = standalone(held.port, max_response_s=6.0)
    try:
        status, payload = call(port, "POST", "/v1/chat/completions", chat())
        check(
            f"a last byte arriving alone is relayed: the exact answer ({status} {len(payload)} bytes)",
            status == 200 and payload == body,
        )
    finally:
        front.close()
        held.close()


def answer_completion() -> None:
    """A Content-Length answer ends the relay at its last byte, even while the engine keeps the
    connection open; a chunked answer is relayed to its end even when it also (wrongly) declares a
    Content-Length (Transfer-Encoding overrides it, RFC 9112 6.3)."""
    body = b'{"ok": true}'
    held = ScriptedUpstream(
        [
            (0.0, b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"),
            # optional whitespace around the value (legal) is not part of the length
            (0.1, f"Content-Length:  {len(body)} \r\n\r\n".encode() + body[:4]),
            (0.1, body[4:]),
        ],
        hold_s=4.0,
    )
    front, events, port = standalone(held.port, max_response_s=6.0)
    try:
        began = time.monotonic()
        status, payload = call(port, "POST", "/v1/chat/completions", chat())
        took = time.monotonic() - began
        check(
            f"a complete Content-Length answer ends the relay at its last byte while the engine holds the connection ({status} {payload!r} {took:.2f}s)",
            status == 200 and payload == body and took < 2.0,
        )
        time.sleep(0.2)
        check(
            f"... and is not reported as a client disconnect or a deadline ({events})",
            not any(c in ("client_disconnected", "response_deadline_exceeded") for _, c in events),
        )
    finally:
        front.close()
        held.close()

    chunks = [b"data: one\n\n", b"data: two\n\n", b"data: three\n\n"]
    stream = ScriptedUpstream(
        [
            (
                0.0,
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\nContent-Length: 5\r\nConnection: close\r\n\r\n",
            ),
            *((0.1, f"{len(c):x}\r\n".encode() + c + b"\r\n") for c in chunks),
            (0.1, b"0\r\n\r\n"),
        ],
        hold_s=0.0,
    )
    front, events, port = standalone(stream.port, max_response_s=5.0)
    try:
        answer = raw(port, request_bytes(port))
        check(
            f"a chunked answer that also declares Content-Length is relayed to its end ({answer[-60:]!r})",
            all(c in answer for c in chunks) and answer.endswith(b"0\r\n\r\n"),
        )
    finally:
        front.close()
        stream.close()


def escaped_fault() -> None:
    """A fault outside the request handler's own guard (here while a connection is set up) reaches
    the server's error hook: one content-free event, never a traceback on stderr."""
    import contextlib
    import io

    held = ScriptedUpstream([], hold_s=0.0)
    front, events, port = standalone(held.port)
    try:
        front.read_budget = lambda: (_ for _ in ()).throw(KeyError("boom"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            raw(port, request_bytes(port), timeout=3.0)
            time.sleep(0.2)
        check(
            f"a fault escaping the handler -> one front_internal_error event, no traceback ({events} {err.getvalue()[:80]!r})",
            ("error", "front_internal_error") in events and err.getvalue() == "",
        )
    finally:
        front.close()
        held.close()


def watchdogs_released() -> None:
    """Each connection's read watchdog ends with its connection (refused before any read too):
    no timer outlives the answers it guarded."""
    import threading

    held = ScriptedUpstream([], hold_s=0.0)
    front, events, port = standalone(held.port, max_response_s=5.0)
    try:
        before = {t for t in threading.enumerate() if isinstance(t, threading.Timer)}
        for _ in range(20):
            call(port, "GET", "/metrics")
        time.sleep(0.3)
        left = [
            t
            for t in threading.enumerate()
            if isinstance(t, threading.Timer) and t not in before and t.is_alive()
        ]
        check(
            f"20 refused requests leave no read watchdog running ({len(left)} left)",
            left == [],
        )
    finally:
        front.close()
        held.close()


def request_line_bound() -> None:
    """A request line over 64 KiB is a typed 414; a connection closed before any byte is answered
    with nothing (and nothing reaches the engine either way)."""
    held = ScriptedUpstream([], hold_s=0.0)
    front, events, port = standalone(held.port)
    try:
        answer = raw(port, b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n")
        check(
            f"a 70 KB request line -> typed 414 request_line_too_long, one answer ({answer[:60]!r})",
            answer.startswith(b"HTTP/1.1 414")
            and b"request_line_too_long" in answer
            and answer.count(b"HTTP/1.") == 1,
        )
        # the bound is exact: a 65536-byte request line (with its CRLF) is read and answered on
        # its merits (a path not allowed here), one byte more is the 414
        at_bound = raw(port, b"GET /" + b"a" * 65520 + b" HTTP/1.1\r\n\r\n")
        over = raw(port, b"GET /" + b"a" * 65521 + b" HTTP/1.1\r\n\r\n")
        check(
            f"request line of exactly 64 KiB is read (typed 404), one byte more is the 414 ({at_bound[:24]!r} {over[:24]!r})",
            at_bound.startswith(b"HTTP/1.1 404") and over.startswith(b"HTTP/1.1 414"),
        )
        silent = raw(port, b"")
        check(f"a connection closed before any byte -> no answer ({silent!r})", silent == b"")
    finally:
        front.close()
        held.close()


def request_bytes(port: int) -> bytes:
    data = json.dumps(chat()).encode()
    head = (
        f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {KEY}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(data)}\r\n\r\n"
    )
    return head.encode() + data


def front_review_findings() -> None:
    """FTF-1003-P3 review (RETURN 2026-12-02): zero retries, no unhandled refusal, and a
    deadline that covers reading the request."""
    # (1) zero retries: an engine that drops the connection is tried exactly once
    drop = Upstream()
    front, events, port = standalone(drop.port)
    try:
        status, payload = call(port, "POST", "/v1/chat/completions", chat())
        time.sleep(0.2)
        check(
            f"zero retries: a dropped engine connection -> typed 502 after exactly one attempt ({status} {payload!r} {drop.accepted})",
            status == 502 and code(payload) == "engine_closed" and drop.accepted == 1,
        )
        status, payload = call(port, "GET", "/v1/models")
        time.sleep(0.2)
        check(f"zero retries: GET as well ({drop.accepted})", status == 502 and drop.accepted == 2)
    finally:
        front.close()
        drop.close()
    gone = p2.free_port()
    front, events, port = standalone(gone)
    try:
        status, payload = call(port, "POST", "/v1/chat/completions", chat())
        check(
            f"no engine listening -> typed 502 engine_unreachable ({status} {payload!r})",
            status == 502 and code(payload) == "engine_unreachable",
        )
    finally:
        front.close()

    # (2) refusals are typed and content-free, never a traceback
    ok = Upstream(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
    front, events, port = standalone(ok.port)
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            for label, request, status_line, want in (
                (
                    "a non-ASCII digit length",
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: \xb2\r\n\r\n{}",
                    b"HTTP/1.1 411",
                    b"content_length_required",
                ),
                (
                    "a signed length",
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: +2\r\n\r\n{}",
                    b"HTTP/1.1 411",
                    b"content_length_required",
                ),
                (
                    "an 11-digit length",
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 10000000000\r\n\r\n",
                    b"HTTP/1.1 411",
                    b"content_length_required",
                ),
                (
                    "Content-Length with Transfer-Encoding",
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n{}",
                    b"HTTP/1.1 411",
                    b"content_length_required",
                ),
                (
                    "a body nested past the parser's depth",
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 60000\r\n\r\n"
                    + b"[" * 30000
                    + b"]" * 30000,
                    b"HTTP/1.1 400",
                    b"request_not_json",
                ),
                (
                    "n above 1",
                    b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 8\r\n\r\n{"n": 4}',
                    b"HTTP/1.1 400",
                    b"sampling_multiplier_refused",
                ),
                (
                    "best_of above 1",
                    b'POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 14\r\n\r\n{"best_of": 2}',
                    b"HTTP/1.1 400",
                    b"sampling_multiplier_refused",
                ),
                (
                    "an Authorization with a control byte",
                    b"GET /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer a\x01b\r\n\r\n",
                    b"HTTP/1.1 400",
                    b"authorization_malformed",
                ),
                (
                    "an obs-folded Authorization",
                    b"GET /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer a\r\n b\r\n\r\n",
                    b"HTTP/1.1 400",
                    b"authorization_malformed",
                ),
                (
                    "two Authorization headers",
                    b"GET /v1/models HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer a\r\nAuthorization: Bearer b\r\n\r\n",
                    b"HTTP/1.1 400",
                    b"authorization_malformed",
                ),
                (
                    "an upper-case path",
                    b"GET /V1/models HTTP/1.1\r\nHost: x\r\n\r\n",
                    b"HTTP/1.1 404",
                    b"path_not_allowed",
                ),
                (
                    "a padded path",
                    b"GET /v1/models%20 HTTP/1.1\r\nHost: x\r\n\r\n",
                    b"HTTP/1.1 404",
                    b"path_not_allowed",
                ),
            ):
                answer = raw(port, request)
                check(
                    f"typed refusal: {label} -> {status_line.decode()} {want.decode()} ({answer[:70]!r})",
                    answer.startswith(status_line) and want in answer,
                )
            before = ok.accepted
            for extra in ({"n": 1}, {"n": None}, {"best_of": 1}, {"MAX_TOKENS": 99999}, {"N": 4}):
                status, payload = call(port, "POST", "/v1/chat/completions", chat(**extra))
                check(f"admitted: {extra} ({status})", status == 200)
            check("admitted requests reached the engine once each", ok.accepted == before + 5)
            malformed = raw(port, b"NOT A REQUEST\r\n\r\n")
            check(
                f"an unparsable request line -> typed 400 ({malformed[:60]!r})",
                malformed.startswith(b"HTTP/1.1 400")
                and b"request_malformed" in malformed
                and malformed.count(b"HTTP/1.") == 1,
            )
            check(
                "... and nothing else is served on it (one answer, the engine never reached)",
                ok.accepted == before + 5,
            )
        check(
            f"no traceback or header value reaches stderr ({err.getvalue()[:200]!r})",
            "Traceback" not in err.getvalue()
            and "\xb2" not in err.getvalue()
            and err.getvalue() == "",
        )
        refused_codes = {c for level, c in events if level == "warning"}
        check(
            f"each refusal is one content-free event ({sorted(refused_codes)})",
            {
                "content_length_required",
                "request_not_json",
                "sampling_multiplier_refused",
                "authorization_malformed",
                "path_not_allowed",
                "request_malformed",
            }
            <= refused_codes,
        )
        # an internal fault is a typed 500 with a closed code, still no traceback
        original = front._read_body
        front._read_body = lambda handler: (_ for _ in ()).throw(KeyError("boom"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, payload = call(port, "POST", "/v1/chat/completions", chat())
        front._read_body = original
        check(
            f"an internal fault -> typed 500 front_internal_error, no traceback ({status} {payload!r})",
            status == 500 and code(payload) == "front_internal_error" and err.getvalue() == "",
        )
    finally:
        front.close()

    # round 2 (a): zero retries on the connect path too -- a listener that appears ~50 ms after a
    # refused connect is never tried
    import threading
    from unittest import mock

    late_port = p2.free_port()
    late_accepts: list[int] = []
    front, events, port = standalone(late_port)
    answered = threading.Event()

    def appear_late() -> None:
        time.sleep(0.05)
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", late_port))
        listener.listen(4)
        listener.settimeout(0.1)
        until = time.monotonic() + 1.5
        while time.monotonic() < until:
            try:
                conn, _ = listener.accept()
                late_accepts.append(1)
                conn.close()
            except TimeoutError:
                continue
        listener.close()
        answered.set()

    engine_connects: list[int] = []
    real_connect = socket.create_connection

    def counted(address: Any, *args: Any, **kwargs: Any) -> Any:
        if address[1] == late_port:
            engine_connects.append(1)  # every attempt at the engine, immediate retries included
        return real_connect(address, *args, **kwargs)

    try:
        threading.Thread(target=appear_late, daemon=True).start()
        with mock.patch.object(serving_front.socket, "create_connection", counted):
            status, payload = call(port, "POST", "/v1/chat/completions", chat())
        answered.wait(5)
        check(
            f"zero retries: a refused engine connect -> 502 engine_unreachable after exactly one attempt, a late listener never tried ({status} {payload!r} {engine_connects} {late_accepts})",
            status == 502
            and code(payload) == "engine_unreachable"
            and engine_connects == [1]
            and late_accepts == [],
        )
    finally:
        front.close()

    # round 2 (b): the request-read watchdog is cancelled once the request is read -- an answer
    # that streams past the read budget arrives whole
    class SlowUpstream(Upstream):
        def __init__(self) -> None:
            super().__init__(None)
            self.listener.close()
            self.listener = socket.socket()
            self.listener.bind(("127.0.0.1", 0))
            self.listener.listen(4)
            self.port = self.listener.getsockname()[1]

            def serve() -> None:
                try:
                    conn, _ = self.listener.accept()
                except OSError:
                    return
                with conn:
                    conn.recv(65536)
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                    )
                    for index in range(6):
                        time.sleep(0.3)
                        conn.sendall(f"data: {index}\n\n".encode())

            threading.Thread(target=serve, daemon=True).start()

    slow = SlowUpstream()
    with mock.patch.object(serving_front, "HEADER_TIMEOUT_S", 0.5):
        front, events, port = standalone(slow.port, max_response_s=10.0)
        try:
            began = time.monotonic()
            status, payload = call(port, "POST", "/v1/chat/completions", chat(stream=True))
            took = time.monotonic() - began
            check(
                f"a read request is no longer under the read budget: a 1.8 s stream past a 0.5 s budget arrives whole ({status} {payload.count(b'data:')} chunks {took:.2f}s {events})",
                status == 200
                and payload.count(b"data:") == 6
                and ("warning", "request_read_timeout") not in events,
            )
        finally:
            front.close()
            slow.close()

    # close() ends the listener: the serving port refuses connections afterwards
    front, events, port = standalone(p2.free_port())
    status, _ = call(port, "GET", "/health/live", auth=False)
    front.close()
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        closed = False
    except ConnectionRefusedError:
        closed = True
    check(
        f"close: the front answered ({status}) and its port refuses connections once closed",
        status == 200 and closed,
    )

    # (3) the deadline covers reading the request: slow headers and slow bodies are closed
    front, events, port = standalone(ok.port, max_response_s=1.0)
    try:
        for label, head, trickle in (
            ("slow headers", b"GET /v1/models HTTP/1.1\r\n", b"X-Slow: y\r\n"),
            (
                "a slow body",
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: 400\r\n\r\n",
                b"{",
            ),
        ):
            conn = socket.create_connection(("127.0.0.1", port), timeout=10)
            began = time.monotonic()
            conn.sendall(head)
            closed_at = None
            for _ in range(40):
                time.sleep(0.25)
                try:
                    conn.sendall(trickle)
                    conn.setblocking(False)
                    data = conn.recv(65536)
                    conn.setblocking(True)
                    if data == b"" or data.startswith(b"HTTP/1.1"):
                        closed_at = time.monotonic() - began
                        if label == "a slow body":
                            # the read deadline shuts only the read side, so the front still
                            # answers its typed refusal before it closes (never a bare close)
                            check(
                                f"slow body: the deadline answers a typed 400 request_incomplete ({data[:60]!r})",
                                data.startswith(b"HTTP/1.1 400") and b"request_incomplete" in data,
                            )
                        break
                except BlockingIOError:
                    conn.setblocking(True)
                except OSError:
                    closed_at = time.monotonic() - began
                    break
            conn.close()
            check(
                f"{label}: closed by the request deadline ({closed_at})",
                closed_at is not None and closed_at < 2.5,
            )
        check(
            "slow requests are logged request_read_timeout",
            sum(1 for _l, c in events if c == "request_read_timeout") == 2,
        )
        held = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(6)]
        for conn in held:
            conn.sendall(b"GET /health/live HTTP/1.1\r\n")
        time.sleep(1.6)
        status, _ = call(port, "GET", "/health/live", auth=False)
        check(
            f"trickling connections cannot hold every slot past the deadline ({status})",
            status == 200,
        )
        for conn in held:
            conn.close()
    finally:
        front.close()
        ok.close()


FAIL_CLOSED = """
import sys, time
sys.path[:0] = [sys.argv[1]]
from workers.deploy.adapters.vllm_adapter.serving_front import FrontLimits, ServingFront
front = ServingFront(bind_host="127.0.0.1", port=int(sys.argv[2]), engine_port=int(sys.argv[3]),
    limits=FrontLimits(1024, 8, 5.0, 1), health=lambda w: (200, b"{}"), event=lambda l, c: None)
front.start()
print("listening", flush=True)
time.sleep(600)
"""


def front_fails_closed() -> None:
    port = p2.free_port()
    process = subprocess.Popen(
        [sys.executable, "-c", FAIL_CLOSED, str(ROOT), str(port), str(p2.free_port())],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    try:
        check("fail closed: the front listens", process.stdout.readline().strip() == "listening")
        status, _ = call(port, "GET", "/health/live", auth=False)
        check(f"fail closed: answering while its process lives ({status})", status == 200)
    finally:
        os.kill(process.pid, signal.SIGKILL)
        process.wait(10)
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        refused = False
    except ConnectionRefusedError:
        refused = True
    check("fail closed: the serving port refuses connections once the controller dies", refused)


def main() -> None:
    # Cheapest first (measured): under MUTATION_GATE_MUTANT a mutant stops at its first failed
    # check, so the sections that cost under a second run before the deadline-bound front proofs.
    controller_never_writes_front_port()
    health_answer_split()
    serving_port_held()
    start_help()
    ftf_1005_row_helper()
    listeners_close_promptly()
    deadline_edge()
    health_checks_through_front()
    refusal_evidence()
    cli_evidence()
    front_fails_closed()
    answer_tracking()
    escaped_fault()
    watchdogs_released()
    lifecycle_evidence()
    front_wiring()
    failure_evidence()
    answer_completion()
    relay_target_proof()
    request_line_bound()
    front_allow_list_and_bounds()
    front_deadline_and_capacity()
    front_review_findings()
    failures = FAILURES + p2.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
