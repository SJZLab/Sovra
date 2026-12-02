#!/usr/bin/env python3
# mypy: disable-error-code="attr-defined,index,misc,union-attr"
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
import sys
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

cli, vc, p1 = p2.cli, p2.vc, p2.p1
CID = "FTF-1003-P3"
FAILURES: list[str] = []


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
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


def refusal_evidence() -> None:
    with world() as (fx, gate, factory):
        case = p2.Case(fx, gate, factory)
        sink = instrumented(case)
        refused = case.start("flagged", {**p2.SERVING, "host": "0.0.0.0"})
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
        blocked = case.start("blocked")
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
            "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
            "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
            "SOVRA_SERVING_RUN_DIR": str(fx.base),
            "SOVRA_SERVING_MIN_VRAM_GB": "8",
            "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
        }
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


def main() -> None:
    lifecycle_evidence()
    refusal_evidence()
    failure_evidence()
    cli_evidence()
    failures = FAILURES + p2.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"{len(failures)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
