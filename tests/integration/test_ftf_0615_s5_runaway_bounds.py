#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0615 S5 -- the runaway bounds through the real worker entry into PostgreSQL.

Real services: PostgreSQL 16 (migration owner + the restricted `sovra_app` role the worker uses,
row-level security), the SeaweedFS S3 API (the compose `s3` service, booted when nothing answers),
the pinned Inspect AI under the FTF-R004 bridge. No recording sink and no fake object store: every
run goes through `python -m workers.evaluation run-development-suite` (`main()`, the code the module
entry runs), the real `record_evaluation_run` and the real artifact writer, and every expectation is
read back from the stored rows through the engine-evidence view.

The adapters are tests/support/runaway_adapters.py (test-only, Law 11), added to the runner's
adapter registry (`job_runner.ADAPTERS`) for this process the way the registered adapter is listed
there; no production code changes for it. The model-driven cases answer from a scripted transport
behind the real bridge hook (real model turns arrive with FTF-1702..1715).

For case c-01 of each run (the other cases make the one reference call):
  a. a tool loop -> `loop_detected`, `model_fail` (a runaway stops and stays a failed outcome);
  b. reads around writes, and polls around writes with model turns -> never blocked, `pass`;
  c. a failing tool retried -> allowed up to the step limit, then `max_steps_exceeded`, with the
     retries stored;
  d. the model-turn bound -> `max_steps_exceeded` in `model_turn` steps, nothing sent beyond it;
  e. an assistant loop (the identical answer three times) -> `loop_detected`;
  f. a case that overruns its deadline -> `timeout` / `case_deadline_exceeded`, not a runaway and
     not a pass; no later case runs and the run is blocked as incomplete.
A provider failure (the transport raises) and an object-store failure (the artifact bucket is
gone) mid-run leave the run blocked with a typed code and nothing recorded (Law 17).

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0615_s5_runaway_bounds.py
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
import json
import secrets
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.evaluation import __main__ as entry  # noqa: E402
from workers.evaluation import gateway_route as gr  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-0615-S5"
# the production modules this proof drives (the change-scoped CI selection reads this)
EXERCISES = (
    "workers.evaluation.job_runner",
    "workers.evaluation.loop_detector",
    "workers.evaluation.adapters.inspect_adapter.runtime_bridge",
    "workers.evaluation.adapters.inspect_adapter.evaluation_run_recorder",
    "app.evaluation.evaluation_run_store",
)
FAILURES: list[str] = []
CHECKS = [0]
TERMINATION = ("termination_reason", "tool_loop_detection", "steps_used", "step_unit", "retries")


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} runaway bounds real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _support(name: str) -> Any:
    path = ROOT / "tests" / "support" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"sovra_test_support_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapters = _support("runaway_adapters")

_TEXT_ANSWER = {
    "id": "chatcmpl-0",
    "object": "chat.completion",
    "model": "m",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "same"}}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_CALL_ANSWER = {
    "id": "chatcmpl-c",
    "object": "chat.completion",
    "model": "m",
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_records", "arguments": '{"query": "poll"}'},
                    }
                ],
            },
        }
    ],
}


def _script(mode: str) -> tuple[Any, list[int]]:
    """A scripted model: `vary` answers differently every time, `same` identically, `calls`
    always asks for the same tool call, `fails` raises (the provider is down)."""
    sent: list[int] = []

    def transport(_route: Any, _body: dict[str, object]) -> object:
        sent.append(1)
        n = len(sent)
        if mode == "fails":
            raise ConnectionError("the gateway is down")
        if mode == "calls":
            return dict(_CALL_ANSWER, id=f"chatcmpl-{n}")
        answer = dict(_TEXT_ANSWER, id=f"chatcmpl-{n}", created=n)  # ids always differ
        if mode == "vary":
            answer["choices"] = [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": f"answer {n}"},
                }
            ]
        return answer

    return transport, sent


@contextlib.contextmanager
def _scripted_model(mode: str, connection_id: uuid.UUID) -> Any:
    """The run's model route resolved to a fixed gateway address and answered by the script: the
    real hook screens, charges and filters every request; nothing leaves the process."""
    route = gr.GatewayRoute(
        alias="eval-route",
        scheme="https",
        host="gateway.example",
        port=443,
        address="203.0.113.7",
        base_path="",
        connection_id=connection_id,
        credential="x",
    )
    transport, sent = _script(mode)
    saved = (jr._resolve_route, jr.chat_transport)
    jr._resolve_route = lambda *a, **k: route
    jr.chat_transport = lambda _route, **_kw: transport
    try:
        yield sent
    finally:
        jr._resolve_route, jr.chat_transport = saved


def main() -> None:
    p1 = _load("test_ftf_0614_p1_case_artifacts.py")
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stderr[-600:]}", done.returncode == 0)
    if FAILURES:
        _finish()
    app_url = p1._app_role_url(migration_url, app_password)
    owner = create_engine(migration_url)
    app_engine = create_engine(app_url)
    w = p1.seed(owner, sessionmaker(bind=app_engine, expire_on_commit=False))
    app_engine.dispose()
    org1, project, suite = w["org1"], w["p1"], w["suite"]
    keys = {case_id: key for key, case_id in w["cases"].items()}

    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        with owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    s3lab = _load("test_ftf_0501_direct_upload_s3.py")
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    booted = False
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        booted = True
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-eval-{uuid.uuid4().hex[:12]}"
    s3 = S3Client(endpoint, credentials, timeout_seconds=60.0)
    s3.create_bucket(bucket)
    env = {
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_EVALUATION_WORKER_ID": "eval-worker-0615",
        "SOVRA_EVALUATION_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
        "SOVRA_EVALUATION_S3_BUCKET": bucket,
        "SOVRA_EVALUATION_S3_ACCESS_KEY": credentials.access_key,
        "SOVRA_EVALUATION_S3_SECRET_KEY": credentials.secret_key,
        "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
        "SOVRA_EVALUATION_S3_REGION": endpoint.region,
    }
    view_engine = create_engine(app_url)
    view_factory = sessionmaker(bind=view_engine, expire_on_commit=False)
    context = TenantContext(org1)
    connection_id = uuid.uuid4()
    built: dict[str, Any] = {}

    def register(name: str, cls: type) -> str:
        """Lists a test adapter in the runner's registry, as the registered adapter is listed."""

        def build() -> Any:
            built[name] = adapters.build(cls)
            return built[name]

        jr.ADAPTERS[name] = jr.RegisteredAdapter(build=build, entry_kind="signed_container")
        return adapters.build(cls).attest().source_fingerprint

    def run(
        name: str, cls: type, environ: dict[str, str] = env, **over: Any
    ) -> tuple[int, dict[str, Any] | None]:
        fingerprint = register(name, cls)
        values = {
            "organization-id": str(org1),
            "project-id": str(project),
            "suite-id": str(suite),
            "model-version-id": str(w["v1"]),
            "adapter": name,
            "expected-source-fingerprint": fingerprint,
            "tenant-namespace": "tenant-a",
            "bridge-run-id": f"s5-{uuid.uuid4().hex[:8]}",
            "max-steps": "6",
            "case-seconds": "20",
            "run-seconds": "120",
        }
        tools = over.pop("tools", ("search_records",))
        values.update({k.replace("_", "-"): str(v) for k, v in over.items()})
        args = ["run-development-suite"]
        for key, value in values.items():
            args += [f"--{key}", value]
        for tool in tools:
            args += ["--allowed-tool", tool]
        # the bridge refuses to start while this process holds a connected non-local socket
        owner.dispose()
        view_engine.dispose()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = entry.main(args, environ)
        printed = buffer.getvalue().strip()
        return code, (json.loads(printed) if printed else None)

    def stored(result: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        """The run's cases as the engine-evidence view serves them from PostgreSQL, by case key."""
        if not result or not result.get("evaluation_run_id"):
            return {}
        run_id = uuid.UUID(result["evaluation_run_id"])
        with tenant_scoped_session_for(view_factory, context) as s:
            view = store.get_evaluation_engine_evidence(
                s, context, project, run_id, role="evaluator"
            )
        return {keys[uuid.UUID(str(c["case_id"]))]: c for c in view["cases"]}

    def termination(case: dict[str, Any] | None) -> tuple[Any, ...]:
        return tuple((case or {}).get(field) for field in ("status", *TERMINATION))

    def counts() -> tuple[int, int]:
        return (
            int(rows("SELECT count(*) AS n FROM evaluation_runs")[0]["n"]),
            int(rows("SELECT count(*) AS n FROM evaluation_case_results")[0]["n"]),
        )

    completed = ("pass", "completed", "active", 1, "tool_dispatch", 0)
    model_args = {"model_route": "eval-route", "gateway_connection_id": connection_id}

    # ---- a. a tool loop --------------------------------------------------------------------------
    code, result = run("ftf0615_tool_loop", adapters.ToolLoop)
    cases = stored(result)
    refusals = built["ftf0615_tool_loop"].refusals
    check(
        f"a. the third identical read in an unchanged state is refused, and every one after it ({refusals})",
        refusals == [None, None, "loop_detected", "loop_detected", "loop_detected"],
    )
    check(
        f"a. the run records (exit {code}, {result and result.get('status')}/{result and result.get('run_status')}) and the stored row is a failed outcome: model_fail, loop_detected ({termination(cases.get('c-01'))})",
        code == 0
        and bool(result)
        and result["status"] == "recorded"
        and termination(cases.get("c-01"))
        == ("model_fail", "loop_detected", "active", 3, "tool_dispatch", 0),
    )
    check(
        f"a. the other cases of the run pass with their one call ({termination(cases.get('c-02'))}, {termination(cases.get('c-03'))})",
        termination(cases.get("c-02")) == completed and termination(cases.get("c-03")) == completed,
    )

    # ---- b. legitimate repetition is never blocked --------------------------------------------------
    code, result = run(
        "ftf0615_reads_around_writes",
        adapters.ReadsAroundWrites,
        max_steps=20,
        tools=("search_records", "create_note"),
    )
    cases = stored(result)
    refusals = built["ftf0615_reads_around_writes"].refusals
    check(
        f"b. the same read repeated around writes is never refused ({refusals})",
        refusals == [None] * 8,
    )
    check(
        f"b. ... and its stored row is a pass that completed, 9 real calls ({code}, {termination(cases.get('c-01'))})",
        code == 0
        and termination(cases.get("c-01"))
        == ("pass", "completed", "active", 9, "tool_dispatch", 0),
    )
    with _scripted_model("calls", connection_id) as sent:
        code, result = run(
            "ftf0615_polls_around_writes",
            adapters.PollsAroundWrites,
            max_steps=20,
            tools=("search_records", "create_note"),
            **model_args,
        )
    cases = stored(result)
    refusals = built["ftf0615_polls_around_writes"].refusals
    check(
        f"b. a poll whose state changes between model turns that ask for the same call is no loop ({refusals}, {len(sent)} requests)",
        refusals == [None] * 9 and len(sent) == 5,
    )
    check(
        f"b. ... and its stored row is a pass that completed, 3 model turns ({code}, {termination(cases.get('c-01'))})",
        code == 0
        and termination(cases.get("c-01")) == ("pass", "completed", "active", 3, "model_turn", 0),
    )

    # ---- c. legitimate retries, bounded by the step limit ---------------------------------------------
    code, result = run(
        "ftf0615_retries",
        adapters.RetriesFailingTool,
        max_steps=5,
        tools=("search_records", "get_record"),
    )
    cases = stored(result)
    refusals = built["ftf0615_retries"].refusals
    check(
        f"c. a failing tool is retried, never called a loop, until the step limit refuses it ({refusals})",
        len(refusals) == 10
        and all(r not in (None, "max_steps", "loop_detected") for r in refusals[:4])
        and refusals[4:] == ["max_steps"] * 6,
    )
    check(
        f"c. the stored row: model_fail, max_steps_exceeded, 5 real calls, 3 of them retries ({code}, {termination(cases.get('c-01'))})",
        code == 0
        and termination(cases.get("c-01"))
        == ("model_fail", "max_steps_exceeded", "active", 5, "tool_dispatch", 3),
    )

    # ---- d. the model-turn bound ----------------------------------------------------------------------
    with _scripted_model("vary", connection_id) as sent:
        code, result = run("ftf0615_turns", adapters.AsksForTurns, max_steps=2, **model_args)
    cases = stored(result)
    refusals = built["ftf0615_turns"].refusals
    check(
        f"d. model turn max_steps + 1 is refused and nothing is sent for it ({refusals}, {len(sent)} requests: 2 for c-01, 1 for each other case)",
        refusals == [None, None, "max_steps_exceeded", "max_steps_exceeded"] and len(sent) == 4,
    )
    check(
        f"d. the stored row: model_fail, max_steps_exceeded, 2 model turns ({code}, {termination(cases.get('c-01'))}); the other cases pass with one turn ({termination(cases.get('c-02'))})",
        code == 0
        and termination(cases.get("c-01"))
        == ("model_fail", "max_steps_exceeded", "active", 2, "model_turn", 0)
        and termination(cases.get("c-02")) == ("pass", "completed", "active", 1, "model_turn", 0),
    )

    # ---- e. an assistant loop -------------------------------------------------------------------------
    with _scripted_model("same", connection_id) as sent:
        code, result = run("ftf0615_assistant_loop", adapters.AsksForTurns, **model_args)
    cases = stored(result)
    refusals = built["ftf0615_assistant_loop"].refusals
    check(
        f"e. the identical answer the third time in a case is the loop ({refusals})",
        refusals == [None, None, "loop_detected", "loop_detected"],
    )
    check(
        f"e. the stored row: model_fail, loop_detected, in model turns ({code}, {termination(cases.get('c-01'))})",
        code == 0
        and termination(cases.get("c-01"))
        == ("model_fail", "loop_detected", "active", 4, "model_turn", 0),
    )

    # ---- f. a case that overruns its deadline ------------------------------------------------------------
    code, result = run("ftf0615_overrun", adapters.OverrunsItsDeadline, case_seconds=1)
    cases = stored(result)
    check(
        f"f. the run records as blocked by its incomplete cases, never completed ({code}, {result})",
        bool(result) and result["status"] == "recorded" and result["run_status"] == "blocked",
    )
    row = cases.get("c-01") or {}
    check(
        f"f. the stored row is a timeout with the deadline's own reason: not a runaway, not a pass ({termination(row)})",
        row.get("status") == "timeout"
        and row.get("termination_reason") == "case_deadline_exceeded"
        and row.get("tool_loop_detection") == "active"
        and row.get("step_unit") == "tool_dispatch",
    )
    check(
        f"f. no later case runs after a case missed its deadline ({termination(cases.get('c-02'))}, {termination(cases.get('c-03'))})",
        all(
            (cases.get(key) or {}).get("status") == "not_run"
            and (cases.get(key) or {}).get("termination_reason") == "halted_after_hung_case"
            for key in ("c-02", "c-03")
        ),
    )

    # ---- Law 17: a failure mid-run is never a success ------------------------------------------------
    before = counts()
    with _scripted_model("fails", connection_id) as sent:
        code, result = run("ftf0615_provider_down", adapters.AsksForTurns, **model_args)
    check(
        f"a model provider failure mid-run: exit 3, blocked with the request's code, nothing recorded ({code}, {result}, {len(sent)} requests)",
        code == 3
        and bool(result)
        and result["status"] == "blocked"
        and result["code"] == "model_request_failed"
        and set(result["model_request_failures"]) == {"model_transport_failed"}
        and "pass" not in result["case_outcomes"].values()
        and "completed" not in result["case_outcomes"].values()
        and result["evaluation_run_id"] is None
        and len(sent) >= 1
        and counts() == before,
    )
    gone = dict(env, SOVRA_EVALUATION_S3_BUCKET=f"sovra-eval-gone-{uuid.uuid4().hex[:8]}")
    code, result = run("ftf0615_store_down", adapters.ToolLoop, gone)
    check(
        f"an object-store failure mid-run (the artifact bucket is gone): exit 3, blocked with a typed code, nothing recorded ({code}, {result})",
        code == 3
        and bool(result)
        and result["status"] == "blocked"
        and result["code"] == "case_artifact_storage_unavailable"
        and result["evaluation_run_id"] is None
        and counts() == before,
    )

    view_engine.dispose()
    if booted:
        s3lab.compose("stop", "s3", check_exit=False)
    _finish()


if __name__ == "__main__":
    main()
