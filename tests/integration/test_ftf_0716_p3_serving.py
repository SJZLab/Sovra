#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
"""FTF-0716-P3 -- the factory adapter served on the simulated GPU with the tool protocol, on real
services and a real adapter: the pinned Axolotl trains a LoRA adapter on CPU (FTF-R003), FTF-0715
packages it, stores it in the real SeaweedFS S3 API (SSE-C) and registers it on real PostgreSQL 16
as `sovra_app` under row-level security against the project's local base version, FTF-0716-P1
materialises it under the serving root; then the REAL entry `python -m workers.deploy serving
start` (tests/tasks/ftf_1003_serving_harness.py: the simulated GPU host only) serves it:

  - S1 the base (its recorded `hermes` parser) with the factory adapter as a route: the adapter
    gate approves the package from its verified materialised copy; the route is compiled to that
    copy; readiness passes the adapter probe AND the tool-call round trip on the base and on the
    adapter route; the listing is the base and the adapter under it; the adapter route answers as
    its own files; a client's tool request on the adapter route gets a structured call; status
    says tool_calls served; stop closes the record and releases the lease;
  - S2 an engine whose adapter route answers the auto call as text, or truncates it, never reads
    ready (the base route passes: only the adapter-route round trip sees it);
  - S3 the materialised copy changed on disk: REFUSED before anything is leased or launched;
  - S4 the serving root not configured: REFUSED, nothing leased or launched;
  - S5 the reference answer P2 records (profile cpu-peft) is refused for a comparison with the
    answer of this serving profile (vLLM on the simulated GPU): `served_answer_simulated`, and on a
    real GPU profile `reference_profile_differs` (FTF-1004-F1's same-profile rule).

The engine is the FTF-1003 STAND-IN, the same one FTF-1004-P2 and FTF-1006-P2 certified: it routes
each adapter name to the directory it was given and answers from that directory's bytes, and it
stands in for the tool PROTOCOL only. It applies no weights. What the pinned vLLM makes of this
adapter on a GPU, and the tool protocol on a real tool-capable model, are owed on real hardware
(docs/certifications/gpu-owed.md). On a host without the engine environment set
FTF1003_NO_ENGINE_IDENTITY=1.

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD and Docker (SeaweedFS).
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0716_p3_serving.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
API_ROOT = ROOT / "apps" / "api"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # helpers only; its suites do not run
    return module


reg: Any = _load("ftf_0715_p2_registration", HERE / "test_ftf_0715_p2_registration.py")
rr: Any = _load("ftf_r003_p3_real_run", HERE / "test_ftf_r003_p3_real_run.py")
s3lab: Any = _load("ftf_0501_direct_upload_s3", HERE / "test_ftf_0501_direct_upload_s3.py")
p2i: Any = _load("ftf1003p2i_for_0716_p3", HERE / "test_ftf_1003_p2_serving.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import adapter_reload_probe as arp  # noqa: E402
from workers.training import artifact_reload_inference as ari  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

from app.artifacts.artifact_crud import ActorInfo  # noqa: E402
from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402
from app.auth.organization_workspace_schema import Organization, Workspace  # noqa: E402
from app.model_versions.model_version_schema import ModelVersion  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-0716-P3"
FAILURES: list[str] = []
CHECKS = [0]
LICENSE_ID = "apache-2.0"
KEY = "sk-integration-0716-p3"
SERVED = "support-agent-v7"
ACTOR = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0716-p3")


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def assign_candidate(owner: Any, org: uuid.UUID, project: uuid.UUID, version: uuid.UUID) -> None:
    with owner.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO model_role_assignments (organization_id, project_id, model_version_id, role, "
                "assigned_by, request_id, idempotency_key, request_sha256) "
                "VALUES (:o, :p, :v, 'candidate', 'seed', 'r', :k, :h)"
            ),
            {
                "o": str(org),
                "p": str(project),
                "v": str(version),
                "k": f"k-{version}",
                "h": "0" * 64,
            },
        )


def servable_scene(owner: Any, base: Any, location: str, digest: str) -> tuple[uuid.UUID, ...]:
    """An organization's project whose base is a ready, licensed LOCAL artifact (the verified base's
    copy at `location` under the serving root) and its full-weight version, servable: a validated
    origin, a candidate role, and the tool-call parser its verified template derives."""
    suffix = uuid.uuid4().hex[:10]
    with Session(owner) as session:
        org = Organization(name=f"Org {suffix}", slug=f"org-{suffix}")
        session.add(org)
        session.flush()
        workspace = Workspace(organization_id=org.id, name="Main", slug="main")
        session.add(workspace)
        session.flush()
        project = Project(
            organization_id=org.id,
            workspace_id=workspace.id,
            name=f"p-{suffix}",
            project_type="agentic_product",
            status="active",
            security_profile="standard",
            row_version=1,
            created_by="seed",
        )
        artifact = TrainableArtifact(
            organization_id=org.id,
            display_name=f"base-{suffix}",
            source_type="local_filesystem",
            source_uri=location,
            model_family="llama",
            base_model_revision=base.base_revision,
            weights_digest=digest,
            license_id=LICENSE_ID,
            license_accepted_by="owner@example.test",
            license_accepted_at=datetime.now(UTC),
            trust_remote_code_allowed=False,
            required_python_packages_json=[],
            minimum_gpu_profile_json={},
            status="ready",
        )
        session.add_all([project, artifact])
        session.flush()
        version = ModelVersion(
            organization_id=org.id,
            project_id=project.id,
            version_number=1,
            import_kind="full_weight",
            origin="factory_trained",
            trainable_artifact_id=artifact.id,
            weights_digest=digest,
            base_model_revision=base.base_revision,
            adapter_only=False,
            lineage_completeness="partial",
            tool_call_parser="hermes",
            created_by="seed",
        )
        session.add(version)
        session.flush()
        made = (org.id, project.id, artifact.id, version.id)
        session.commit()
    assign_candidate(owner, made[0], made[1], made[3])
    return made


def call(port: int, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
        method="GET" if body is None else "POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def main() -> None:
    migration_url = reg._required_env("SOVRA_DATABASE_URL")
    app_password = reg._required_env("SOVRA_APP_DB_PASSWORD")
    done = reg._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    _case, prepared, compiled = rr.compiled_job()
    job = prepared.job_directory
    receipt = rr.supervise(compiled, job)
    check("R0 a real CPU training was published", receipt.status == "completed")
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-train-{uuid.uuid4().hex[:12]}"
    S3Client(endpoint, credentials, timeout_seconds=60.0).create_bucket(bucket)
    store = apr.PackageStorage(
        endpoint=endpoint, credentials=credentials, bucket=bucket, sse_c_key=secrets.token_bytes(32)
    )
    work = Path(tempfile.mkdtemp(prefix="ftf0716p3-"))
    try:
        _proof(migration_url, app_password, prepared, compiled, job, store, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if FAILURES:
        print(f"{CID} serving real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} serving real proof: all {CHECKS[0]} checks passed")


def _proof(
    migration_url: str,
    app_password: str,
    prepared: Any,
    compiled: Any,
    job: Path,
    store: apr.PackageStorage,
    work: Path,
) -> None:
    root = work / "serving-root"
    root.mkdir()
    base = prepared.base
    location = f"bases/{uuid.uuid4().hex[:12]}"
    shutil.copytree(base.directory, root / location)
    digest = f"sha256:{resolve_local_artifact(root, location).manifest_sha256}"
    owner = create_engine(migration_url)
    app_url = reg._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    org, project, base_artifact, base_version = servable_scene(owner, base, location, digest)
    refs = fp.BaseRefs(
        trainable_artifact_id=str(base_artifact),
        base_model_revision=base.base_revision,
        weights_digest=digest,
        base_manifest_sha256=sv.base_manifest_sha256(base.directory),
        tokenizer_revision=base.base_revision,
        chat_template_sha256=base.tokenizer_config.chat_template_sha256,
        license_id=LICENSE_ID,
        tokenizer_files=tuple(
            (item.path, item.sha256)
            for item in sorted(base.files, key=lambda f: f.path)
            if item.path in fp.TOKENIZER_FILES
        ),
    )
    registered = apr.package_and_register(
        job_directory=job,
        base=refs,
        training_config_sha256=compiled.training_config_sha256,
        organization_id=org,
        project_id=project,
        storage=store,
        session_factory=factory,
        actor=ACTOR,
    )
    version = registered.model_version_id
    assign_candidate(owner, org, project, version)
    materialised = ari.materialise_version(
        factory,
        store,
        organization_id=org,
        project_id=project,
        model_version_id=version,
        approved_root=root,
        serving_roots=(root,),
        actor=ACTOR,
    )
    copy = root / materialised.location
    live(owner, app_url, work, root, org, project, base_version, version, copy)
    # S5: the reference P2 records on this adapter, refused for a comparison across profiles
    reference = arp.probe_reload_version(
        factory,
        organization_id=org,
        project_id=project,
        model_version_id=version,
        serving_roots=(root,),
        actor=ACTOR,
        interpreter=sys.executable,
    )
    for label, profile, simulated, code in (
        ("vLLM on the simulated GPU", "vllm-0.34.0:simulated", True, "served_answer_simulated"),
        ("vLLM on a real GPU profile", "vllm-0.34.0:nvidia-l4", False, "reference_profile_differs"),
    ):
        try:
            arp.reference_for_profile(reference, serving_profile=profile, simulated=simulated)
            got = "no refusal"
        except arp.ReloadProbeError as exc:
            got = exc.code
        check(
            f"S5 the cpu-peft reference of this adapter is refused for a comparison with {label} ({got})",
            got == code,
        )


def live(
    owner: Any,
    app_url: str,
    work: Path,
    root: Path,
    org: uuid.UUID,
    project: uuid.UUID,
    base_version: uuid.UUID,
    version: uuid.UUID,
    copy: Path,
) -> None:
    run_dir = work / "run"
    run_dir.mkdir()
    port, health_port = p2i.free_port(), p2i.free_port()
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": str(port),
        "SOVRA_SERVING_HEALTH_PORT": str(health_port),
        "SOVRA_SERVING_ENGINE_PORT": str(p2i.free_port()),
        "SOVRA_SERVING_API_KEY_REF": p2i.p1.SECRET_REF,
        "SOVRA_SERVING_APPROVED_ROOTS": str(root),
        "SOVRA_SERVING_RUN_DIR": str(run_dir),
        "SOVRA_SERVING_MIN_VRAM_GB": "8",
        "SOVRA_SERVING_PROBE_INTERVAL_S": "0.2",
        "SOVRA_SERVING_STOP_GRACE_S": "5",
        "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
        "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(work),
        "FTF1003_TEST_API_KEY": KEY,
        "PYTHONPATH": f"{ROOT}{os.pathsep}{API_ROOT}",
    }

    def start(key: str, mode: str = "serve", **over: str) -> Any:
        config = work / f"serving-{key}.json"
        config.write_text(
            json.dumps(
                {
                    **p2i.SERVING,
                    "max_model_len": 1024,
                    "adapters": ["factory"],
                    "max_lora_rank": 16,
                    "adapter_versions": {"factory": str(version)},
                }
            )
        )
        return subprocess.Popen(
            [
                sys.executable, str(p2i.HARNESS), "serving", "start",
                "--organization-id", str(org), "--project-id", str(project),
                "--model-version-id", str(base_version), "--deployment-key", key,
                "--config", str(config), "--min-free-storage-gb", "1",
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
        )  # fmt: skip

    def row_of(key: str) -> Any:
        with owner.connect() as conn:
            return conn.execute(
                text(
                    f"SELECT id, state, failure_code, provider_ref FROM {p2i.TABLE} "
                    "WHERE deployment_key = :k ORDER BY created_at DESC LIMIT 1"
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

    # S1: served, ready only after the adapter probe and the tool round trip on both routes
    proc = start("factory-live")
    row = wait_state("factory-live", {"ready"}, 240)
    check("S1 the record reaches ready with the factory adapter and tools", row is not None)
    if row is None:
        proc.kill()
        print(proc.communicate()[0][-4000:])
        return
    record = json.loads((run_dir / str(row[0]) / "stand-in-record.json").read_text())
    argv = record["argv"]
    at = argv.index("--lora-modules")
    check(
        f"S1 the route is compiled to the verified materialised copy ({argv[at + 1 : at + 2]})",
        argv[at + 1 : at + 2] == [f"factory={copy}"]
        and argv[argv.index("--tool-call-parser") + 1] == "hermes",
    )
    tool_routes = [
        request["body"].get("model")
        for request in record["requests"]
        if request.get("path") == "/v1/chat/completions" and "tools" in request.get("body", {})
    ]
    check(
        f"S1 readiness ran the tool round trip on the base and on the adapter route ({sorted(set(tool_routes))})",
        {SERVED, "factory"} <= set(tool_routes),
    )
    status, listing = call(port, "/v1/models")
    listed = {m["id"]: m.get("parent") for m in (listing or {}).get("data", [])}
    check(
        f"S1 the serving address lists the base and the factory adapter under it ({listed})",
        status == 200 and listed == {SERVED: None, "factory": SERVED},
    )
    status, answer = call(
        port,
        "/v1/chat/completions",
        {"model": "factory", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
    )
    files = hashlib.sha256()
    for name in ("adapter_config.json", "adapter_model.safetensors"):
        files.update((copy / name).read_bytes())
    content = ((answer or {}).get("choices") or [{}])[0].get("message", {}).get("content")
    check(
        f"S1 the factory route answers as its own materialised files ({content})",
        status == 200 and content == f"adapter {files.hexdigest()[:16]}",
    )
    tool = {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}},
        },
    }
    status, answer = call(
        port,
        "/v1/chat/completions",
        {
            "model": "factory",
            "messages": [{"role": "user", "content": "Where is order A-1?"}],
            "tools": [tool],
            "tool_choice": "auto",
            "max_tokens": 64,
        },
    )
    choice = ((answer or {}).get("choices") or [{}])[0]
    check(
        f"S1 a client's tool request on the factory route gets a structured call ({choice.get('finish_reason')})",
        status == 200
        and choice.get("finish_reason") == "tool_calls"
        and choice.get("message", {}).get("tool_calls", [{}])[0].get("function", {}).get("name")
        == "lookup_order",
    )
    ids_args = ["--project-id", str(project), "--deployment-id", str(row[0])]
    rc, out = p2i.run_cli(["serving", "status", "--organization-id", str(org), *ids_args], env)
    check(
        f"S1 status ready, tool calls served ({rc} {out[-1:]})",
        rc == 0
        and out[-1].get("observed_state") == "ready"
        and out[-1].get("tool_calls") == "served",
    )
    rc, out = p2i.run_cli(["serving", "stop", "--organization-id", str(org), *ids_args], env)
    proc.communicate(timeout=60)
    with owner.connect() as conn:
        lease = conn.execute(
            text("SELECT state FROM compute_device_leases WHERE id = :i"), {"i": row[3]}
        ).scalar()
    final = row_of("factory-live")
    check(
        f"S1 stop: terminated, the lease released ({rc} {final[1]} {lease})",
        rc == 0 and final[1] == "terminated" and final[2] is None and lease == "released",
    )

    # S2: only the adapter route's round trip sees a wrong or truncated tool call
    for key, mode in (
        ("n-text-auto", "adapter_tool_text_auto"),
        ("n-truncated", "adapter_tool_truncated"),
    ):
        failing = start(key, mode=mode, SOVRA_SERVING_STARTUP_TIMEOUT_S="4")
        output, _ = failing.communicate(timeout=180)
        final = row_of(key)
        events = [
            json.loads(line).get("event") for line in output.splitlines() if line.startswith("{")
        ]
        check(
            f"S2 {mode}: the adapter route fails the tool round trip -> never ready, startup_timeout, closed ({failing.returncode} {final})",
            failing.returncode != 0
            and final is not None
            and (final[1], final[2]) == ("terminated", "startup_timeout")
            and "ready" not in events
            and leases() == 0,
        )

    # S3 / S4: refused before anything is leased or launched
    config_file = copy / "adapter_config.json"
    kept = config_file.read_bytes()
    config_file.write_bytes(kept + b" ")
    try:
        refused(start("n-changed"), "n-changed", row_of, leases, "adapter_not_approved",
                "S3 the materialised copy changed on disk")  # fmt: skip
    finally:
        config_file.write_bytes(kept)
    elsewhere = work / "elsewhere"
    elsewhere.mkdir()
    refused(start("n-noroot", SOVRA_SERVING_APPROVED_ROOTS=str(elsewhere)), "n-noroot", row_of,
            leases, None, "S4 the copy's serving root not configured")  # fmt: skip


def refused(proc: Any, key: str, row_of: Any, leases: Any, code: str | None, label: str) -> None:
    output, _ = proc.communicate(timeout=120)
    docs = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    last: dict[str, Any] = next((d for d in reversed(docs) if "status" in d), {})
    check(
        f"{label}: REFUSED{'' if code is None else ' ' + code}, exit 3, no record, no lease "
        f"({proc.returncode} {last.get('status')} {last.get('code')})",
        proc.returncode == 3
        and last.get("status") == "REFUSED"
        and (code is None or last.get("code") == code)
        and row_of(key) is None
        and leases() == 0,
    )


if __name__ == "__main__":
    main()
