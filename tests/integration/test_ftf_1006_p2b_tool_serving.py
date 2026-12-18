#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,misc,assignment,no-untyped-call"
# ruff: noqa: E501
"""FTF-1006-P2b real proof, local placement: tool-call compatibility validation in the real
serving command, with the model version's recorded parser read from a live PostgreSQL 16 as
`sovra_app` (row-level security on).

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
  uv run --no-sync python3 tests/integration/test_ftf_1006_p2b_tool_serving.py

- the pinned engine itself (the engine environment of workers/deploy/vllm_engine): every parser
  name of the Factory table is in that release's own tool-parser registry, and the argv compiled
  for each is accepted by its own serve parser with the values the compiler asked for. On a host
  without the engine environment set FTF1003_NO_ENGINE_IDENTITY=1: these checks are then
  reported NOT RUN and the proof fails unless FTF1006_ALLOW_NO_ENGINE=1 is also set (never in CI);
- the REAL gate (`SqlServingStore.approve` as `sovra_app`) hands the version's recorded parser to
  the controller; another organization cannot read it;
- the REAL entry (`python -m workers.deploy serving start|status|stop`, through
  tests/tasks/ftf_1003_serving_harness.py: the simulated GPU host only): a version with a
  recorded parser its verified template confirms is launched with that parser and reads `ready`
  only after the tool-call round trip went through the serving address; a client's tool request
  gets a structured call; `status` says `tool_calls: served`; `stop` closes the record;
- a version with NO recorded parser (imported before the record existed) is served without tool
  options and `status` says `tool_calls: not_served`;
- negative acceptance, live: a recorded parser the files do not derive, a parser supplied by the
  caller and another organization's version each end REFUSED with no deployment record and no
  lease; an engine that answers the auto call as text (a wrong parser behind a forced call) or
  truncates the call never reads ready.

The engine is the STAND-IN (tests/tasks/ftf_1003_stand_in_engine.py): it stands in for the tool
PROTOCOL only. What the pinned engine's real parser makes of a real model's output is real-GPU
evidence (owed: tests/integration/test_ftf_1006_p2b_real_gpu.py).

NOT proven here: the LiteLLM half of FTF-1006 ("through serving and LiteLLM").
"""

from __future__ import annotations

import copy
import dataclasses
import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path[:0] = [str(ROOT), str(API_ROOT), str(ROOT / "tests" / "tasks")]

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.deploy import serving_store_binding as binding  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402
from workers.deploy.adapters.vllm_adapter import (  # noqa: E402
    tool_call_compatibility_validation as tcv,
)

from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.model_versions.tool_call_parser import TOOL_CALL_MARKUP, TOOL_CALL_PARSERS  # noqa: E402


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2i = _load("ftf1003p2i_for_1006p2b", "tests/integration/test_ftf_1003_p2_serving.py")
p1 = p2i.p1

CID = "FTF-1006-P2b-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
KEY = "sk-integration-key"
BASE = "support-agent-v7"
COUNTER = [7000]
TEMPLATES = {
    "hermes": "{% if tools %}<tools>{{ tools | tojson }}</tools>{% endif %}{{ messages }}<tool_call>",
    "llama3_json": "{% if tools %}{{ tools }}{% endif %}{{ messages }}<|python_tag|>",
    "mistral": "{% if tools %}[AVAILABLE_TOOLS]{{ tools }}{% endif %}{{ messages }}[TOOL_CALLS]",
}
PLAIN = "{{ messages }}"


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def model_files(fx: Any, uri: str, template: str) -> str:
    fx.write(
        uri,
        {
            "config.json": json.dumps(
                {"architectures": ["LlamaForCausalLM"], "model_type": "llama"}
            ),
            "tokenizer_config.json": json.dumps({"chat_template": template}),
            "model.safetensors": p1.safetensors_bytes((0.5, -1.0)),
        },
    )
    return str(fx.digest(uri))


def add_version(
    s: Any, ids: dict[str, Any], name: str, uri: str, digest: str, parser: str | None, **where: Any
) -> None:
    """One approved full-weight version row with its own artifact row and an active role; the
    recorded parser is what import validation would have written (proven in FTF-1006-P2a)."""
    org = where.get("org", ids["org1"])
    project = where.get("project", ids["p1"])
    artifact = TrainableArtifact(
        organization_id=org,
        display_name=f"tools-{uuid.uuid4().hex[:6]}",
        source_type="local_filesystem",
        source_uri=uri,
        model_family="llama",
        base_model_revision="a1b2c3d4e5f6",
        weights_digest=digest,
        license_id="apache-2.0",
        license_accepted_by="seed",
        license_accepted_at=datetime.now(UTC),
        trust_remote_code_allowed=False,
        required_python_packages_json=[],
        minimum_gpu_profile_json={},
        status="ready",
    )
    s.add(artifact)
    s.flush()
    COUNTER[0] += 1
    vid = uuid.uuid4()
    s.execute(
        text(
            "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
            "trainable_artifact_id, weights_digest, base_model_revision, created_by, tool_call_parser) "
            "VALUES (:id, :o, :p, :n, 'full_weight', 'factory_trained', :a, :d, 'a1b2c3d4e5f6', 'seed', :parser)"
        ),
        {
            "id": str(vid),
            "o": str(org),
            "p": str(project),
            "n": COUNTER[0],
            "a": str(artifact.id),
            "d": digest,
            "parser": parser,
        },
    )
    s.execute(
        text(
            "INSERT INTO model_role_assignments (organization_id, project_id, model_version_id, role, assigned_by, "
            "request_id, idempotency_key, request_sha256) VALUES (:o, :p, :v, 'candidate', 'seed', 'r', :k, :h)"
        ),
        {"o": str(org), "p": str(project), "v": str(vid), "k": f"k-{vid}", "h": "0" * 64},
    )
    ids[name] = vid


def seed_tools(owner: Any, fx: Any, ids: dict[str, Any]) -> None:
    hermes = model_files(fx, "models/tool-hermes", TEMPLATES["hermes"])
    plain = model_files(fx, "models/tool-plain", PLAIN)
    with Session(owner) as s:
        add_version(s, ids, "tools", "models/tool-hermes", hermes, "hermes")
        add_version(s, ids, "unrecorded", "models/tool-hermes", hermes, None)
        add_version(s, ids, "wrong", "models/tool-plain", plain, "hermes")
        add_version(
            s,
            ids,
            "org2_tools",
            "models/tool-hermes",
            hermes,
            "hermes",
            org=ids["org2"],
            project=ids["p2"],
        )
        s.commit()


def pinned_engine(fx: Any) -> None:
    """Every row of the Factory table against the pinned release's own registry and parser."""
    if os.environ.get("FTF1003_NO_ENGINE_IDENTITY") == "1":
        print("NOT RUN: the pinned engine checks (FTF1003_NO_ENGINE_IDENTITY=1)", flush=True)
        check(
            "engine: the pinned engine environment is required (set FTF1006_ALLOW_NO_ENGINE=1 only on a host without it, never in CI)",
            os.environ.get("FTF1006_ALLOW_NO_ENGINE") == "1",
        )
        return
    check(
        f"engine: the table is one markup per parser ({TOOL_CALL_PARSERS})",
        tuple(parser for _m, parser in TOOL_CALL_MARKUP) == TOOL_CALL_PARSERS
        and set(TEMPLATES) == set(TOOL_CALL_PARSERS),
    )
    for parser in TOOL_CALL_PARSERS:
        variant = copy.copy(fx)
        variant.model_uri = f"models/engine-{parser}"
        digest = model_files(fx, variant.model_uri, TEMPLATES[parser])
        artifact = dataclasses.replace(
            fx.artifact,
            source_uri=variant.model_uri,
            registry_weights_digest=digest,
            tool_call_parser=parser,
        )
        compiled = sc.compile_serving_inputs(
            fx.request(), declaration=fx.declaration, artifact=artifact
        )
        try:
            result = sc.validate_with_pinned_vllm(compiled)
        except sc.VllmServingConfigError as exc:
            check(
                f"engine: {parser}: the pinned release accepts the compiled argv ({exc.code} {exc.reason})",
                False,
            )
            continue
        check(
            f"engine: {parser} is in the pinned release's own tool-parser registry ({len(result.tool_parsers)} names) and its serve parser reads the compiled options back",
            parser in result.tool_parsers
            and result.namespace["tool_call_parser"] == parser
            and result.namespace["enable_auto_tool_choice"] is True
            and compiled.argv[-3:] == ("--enable-auto-tool-choice", "--tool-call-parser", parser),
        )
    plain = sc.compile_serving_inputs(
        fx.request(), declaration=fx.declaration, artifact=fx.artifact
    )
    check(
        "engine: a configuration without a parser is accepted as before",
        isinstance(sc.validate_with_pinned_vllm(plain), sc.PinnedParserResult),
    )


def gate(factory: Any, ids: dict[str, Any]) -> None:
    org1 = binding.SqlServingStore(factory, ids["org1"], request_id="ftf1006p2b")
    org2 = binding.SqlServingStore(factory, ids["org2"], request_id="ftf1006p2b")
    check(
        "gate: the approved version comes with its recorded parser; a version without one comes with none",
        org1.approve(ids["p1"], ids["tools"]).tool_call_parser == "hermes"
        and org1.approve(ids["p1"], ids["unrecorded"]).tool_call_parser is None
        and org1.approve(ids["p1"], ids["approved"]).tool_call_parser is None,
    )
    # FTF-1006-P2b-A1 (Law 15: served / not_served read from the version's record before): status
    # reads a DEPLOYMENT's compiled parser (0077), asked by its id; a model version id is no
    # deployment and reads `unknown`, whatever the version records (the live `tools-live` and
    # `unrecorded` cases below read served / not_served from real deployments)
    check(
        "gate: tool_calls is asked by deployment id; a version id reads unknown, never the record",
        org1.tool_calls(ids["p1"], ids["tools"]) == "unknown"
        and org1.tool_calls(ids["p1"], ids["unrecorded"]) == "unknown",
    )
    code = p2i.code_of(lambda: org2.approve(ids["p2"], ids["tools"]))
    other = p2i.code_of(lambda: org1.approve(ids["p1"], ids["org2_tools"]))
    check(
        f"gate: another organization cannot approve this version, nor this one another's ({code}, {other})",
        code == "model_version_not_found" and other == "model_version_not_found",
    )
    check(
        "gate: another organization, another project or an unknown id reads `unknown`, never the record",
        org2.tool_calls(ids["p2"], ids["tools"]) == "unknown"
        and org2.tool_calls(ids["p1"], ids["tools"]) == "unknown"
        and org1.tool_calls(ids["q1"], ids["tools"]) == "unknown"
        and org1.tool_calls(ids["p1"], uuid.uuid4()) == "unknown",
    )


def call(port: int, path: str, body: dict | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {KEY}",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=15) as answer:
            return answer.status, json.loads(answer.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except OSError:
        return 0, None


def client_tool_call(port: int) -> tuple[int, dict[str, Any]]:
    status, answer = call(
        port,
        "/v1/chat/completions",
        {
            "model": BASE,
            "messages": [
                {
                    "role": "user",
                    "content": "What is the status of order A-17? Include its history.",
                }
            ],
            "tools": tcv._tools(),
            "tool_choice": "auto",
            "max_tokens": 64,
        },
    )
    calls = ((answer or {}).get("choices") or [{}])[0].get("message", {}).get("tool_calls") or [{}]
    return status, calls[0]


def live(owner: Any, ids: dict[str, Any], fx: Any, app_url: str) -> None:
    run_dir = fx.base / "run-tools"
    run_dir.mkdir()
    port, health_port = p2i.free_port(), p2i.free_port()
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": str(port),
        "SOVRA_SERVING_HEALTH_PORT": str(health_port),
        "SOVRA_SERVING_ENGINE_PORT": str(p2i.free_port()),
        "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
        "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
        "SOVRA_SERVING_RUN_DIR": str(run_dir),
        "SOVRA_SERVING_MIN_VRAM_GB": "8",
        "SOVRA_SERVING_PROBE_INTERVAL_S": "0.2",
        "SOVRA_SERVING_STOP_GRACE_S": "5",
        "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
        "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
        "FTF1003_TEST_API_KEY": KEY,
        "PYTHONPATH": f"{ROOT}{os.pathsep}{API_ROOT}",
    }
    org1, project = str(ids["org1"]), str(ids["p1"])

    def start(
        key: str, version: Any, mode: str = "serve", extra: dict | None = None, **over: str
    ) -> Any:
        config = fx.base / f"serving-{key}.json"
        config.write_text(json.dumps({**p2i.SERVING, **(extra or {})}))
        return subprocess.Popen(
            [
                sys.executable,
                str(p2i.HARNESS),
                "serving",
                "start",
                "--organization-id",
                org1,
                "--project-id",
                project,
                "--model-version-id",
                str(version),
                "--deployment-key",
                key,
                "--config",
                str(config),
                "--min-free-storage-gb",
                "1",
            ],
            cwd=str(ROOT),
            env={
                **env,
                "FTF1003_ENGINE_COMMAND": json.dumps([sys.executable, str(p2i.STAND_IN), mode]),
                **over,
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def row_of(key: str) -> Any:
        with owner.connect() as conn:
            return conn.execute(
                text(
                    f"SELECT id, state, failure_code, provider_ref FROM {p2i.TABLE} WHERE deployment_key = :k ORDER BY created_at DESC LIMIT 1"
                ),
                {"k": key},
            ).first()

    def wait_state(key: str, states: set[str], timeout: float) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = row_of(key)
            if row is not None and row[1] in states:
                return row
            time.sleep(0.2)
        return None

    def leases() -> int:
        with owner.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT count(*) FROM compute_device_leases WHERE state = 'active'")
                ).scalar()
                or 0
            )

    def stop(key: str, proc: Any, row: Any) -> None:
        ids_args = ["--project-id", project, "--deployment-id", str(row[0])]
        rc, out = p2i.run_cli(["serving", "stop", "--organization-id", org1, *ids_args], env)
        check(
            f"{key}: stop -> TERMINATED ({rc} {out[-1:]})",
            rc == 0 and out[-1]["status"] == "TERMINATED",
        )
        proc.communicate(timeout=60)
        final = row_of(key)
        check(
            f"{key}: the record is terminated and no lease is left ({final[1]} {final[2]})",
            proc.returncode == 0
            and final[1] == "terminated"
            and final[2] is None
            and leases() == 0,
        )

    # 1. a recorded parser the verified template confirms
    proc = start("tools-live", ids["tools"])
    row = wait_state("tools-live", {"ready"}, 180)
    check("tools-live: the record reaches ready (the tool-call round trip passed)", row is not None)
    if row is None:
        proc.kill()
        print(proc.communicate()[0][-3000:])
        return
    record = json.loads((run_dir / str(row[0]) / "stand-in-record.json").read_text())
    check(
        f"tools-live: the engine was launched with the version's recorded parser ({record['argv'][-3:]})",
        record["argv"][-3:] == ["--enable-auto-tool-choice", "--tool-call-parser", "hermes"],
    )
    probes = [r for r in record["requests"] if r["method"] == "POST" and "tools" in r["body"]]
    choices = [r["body"].get("tool_choice") for r in probes]
    check(
        f"tools-live: ready came after one authenticated round trip through the serving address: auto call, forced call, tool result ({choices})",
        len(probes) == 3
        and choices[0] == "auto"
        and isinstance(choices[1], dict)
        and choices[2] is None
        and probes[2]["body"]["messages"][-1]["role"] == "tool"
        and all(r["auth"] for r in probes),
    )
    status, tool_call = client_tool_call(port)
    check(
        f"tools-live: a client's tool request through the serving address gets a structured call ({status})",
        status == 200
        and tool_call.get("function", {}).get("name") == tcv.TOOL_NAME
        and json.loads(tool_call["function"]["arguments"])
        == {"order_id": "A-17", "include_history": True},
    )
    ids_args = ["--project-id", project, "--deployment-id", str(row[0])]
    rc, out = p2i.run_cli(["serving", "status", "--organization-id", org1, *ids_args], env)
    check(
        f"tools-live: status ready, tool_calls served ({rc} {out[-1].get('tool_calls')})",
        rc == 0 and out[-1]["observed_state"] == "ready" and out[-1]["tool_calls"] == "served",
    )
    stop("tools-live", proc, row)

    # 2. no recorded parser: served without tool calls, and status says so
    proc = start("unrecorded-live", ids["unrecorded"])
    row = wait_state("unrecorded-live", {"ready"}, 180)
    check("unrecorded-live: a version with no recorded parser reaches ready", row is not None)
    if row is not None:
        record = json.loads((run_dir / str(row[0]) / "stand-in-record.json").read_text())
        check(
            "unrecorded-live: no tool option reached the engine and no tool request was sent, although its template renders tools",
            not {"--enable-auto-tool-choice", "--tool-call-parser"} & set(record["argv"])
            and not [r for r in record["requests"] if "tools" in r.get("body", {})],
        )
        status, _ = client_tool_call(port)
        check(f"unrecorded-live: a client's tool request is not served ({status})", status != 200)
        ids_args = ["--project-id", project, "--deployment-id", str(row[0])]
        rc, out = p2i.run_cli(["serving", "status", "--organization-id", org1, *ids_args], env)
        check(
            f"unrecorded-live: status says tool_calls not_served ({rc} {out[-1].get('tool_calls')})",
            rc == 0 and out[-1]["tool_calls"] == "not_served",
        )
        stop("unrecorded-live", proc, row)
    else:
        proc.kill()

    # 3. negative acceptance: none of these produces a record, a lease or a ready endpoint
    for key, version, extra, code in (
        ("n-mismatch", ids["wrong"], None, "tool_parser_mismatch"),
        ("n-supplied", ids["tools"], {"tool_call_parser": "hermes"}, "serving_flag_not_allowed"),
        (
            "n-supplied-flag",
            ids["tools"],
            {"enable_auto_tool_choice": True},
            "serving_flag_not_allowed",
        ),
        ("n-tenant", ids["org2_tools"], None, "model_version_not_found"),
    ):
        refused = start(key, version, extra=extra)
        output, _ = refused.communicate(timeout=120)
        docs = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        last: dict[str, Any] = next((d for d in reversed(docs) if "status" in d), {})
        check(
            f"negative {key}: REFUSED {code}, exit 3, no record, no lease ({refused.returncode} {last.get('status')} {last.get('code')})",
            refused.returncode == 3
            and (last.get("status"), last.get("code")) == ("REFUSED", code)
            and row_of(key) is None
            and leases() == 0,
        )

    # 4. only visible at the engine: never ready
    # FTF-1006-P2b-A2 (Law 15: `startup_timeout` before): closed with the round trip's own code
    for key, mode, want in (
        ("n-text-auto", "tool_text_auto", "tool_call_in_text"),
        ("n-truncated", "tool_truncated", "tool_call_truncated"),
    ):
        failing = start(key, ids["tools"], mode=mode, SOVRA_SERVING_STARTUP_TIMEOUT_S="3")
        output, _ = failing.communicate(timeout=180)
        final = row_of(key)
        events = [
            json.loads(line).get("event") for line in output.splitlines() if line.startswith("{")
        ]
        check(
            f"negative {key}: the engine fails the tool-call round trip -> never ready, failed {want}, closed ({failing.returncode} {final})",
            failing.returncode != 0
            and final is not None
            and (final[1], final[2]) == ("terminated", want)
            and "ready" not in events
            and leases() == 0,
        )


def main() -> None:
    migration_url = p2i._required_env("SOVRA_DATABASE_URL")
    app_password = p2i._required_env("SOVRA_APP_DB_PASSWORD")
    upgraded = p2i._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head ({upgraded.stderr[-300:]})", upgraded.returncode == 0)
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    owner = create_engine(migration_url)
    app_url = p2i._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url))
    fx = p1.Fixture()
    try:
        pinned_engine(fx)
        ids = p2i.seed(owner, fx)
        seed_tools(owner, fx, ids)
        gate(factory, ids)
        live(owner, ids, fx, app_url)
    finally:
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
