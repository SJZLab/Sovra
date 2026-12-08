#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,misc,assignment"
# ruff: noqa: E501
"""FTF-1003-P2 real proof: the serving deployment record on a live PostgreSQL 16, the real
approval gate, and the real serving controller entry end to end.

Needs SOVRA_DATABASE_URL (the migration role), SOVRA_APP_DB_PASSWORD, and the pinned engine
environment (`uv sync --project workers/deploy/vllm_engine --frozen`). Run as CI does:
  uv run --no-sync python3 tests/integration/test_ftf_1003_p2_serving.py

- migration 0055: upgrade head, downgrade by revision name to its parent, upgrade head; exactly one
  head with 0055 on its chain;
- catalog: `serving_deployments` row-level security ENABLED and FORCED, one `tenant_isolation`
  policy; `sovra_app` has SELECT, INSERT and a column-level UPDATE on state / failure_code /
  updated_at / terminated_at only (no DELETE, no TRUNCATE, no identity UPDATE);
- the lifecycle trigger refuses every transition the lifecycle does not allow and any identity
  change, also for the owner; terminated is final; the live key and live endpoint indexes hold
  across tenants while row-level security hides the other tenant's row;
- the REAL approval gate (`approve_for_serving`, as `sovra_app`): an approved, validated,
  role-assigned, weight-backed, local, license-accepted version passes; each missing condition is
  its own refusal; another organization's or another project's version is `model_version_not_found`;
- the REAL entry (`python -m workers.deploy serving ...`) as subprocesses against this database:
  `start` (through tests/tasks/ftf_1003_serving_harness.py: the simulated GPU host only) with the
  stand-in engine reaches `ready` from the real probe, `status` / `health` answer from the
  controller, another organization gets `deployment_not_found`, `stop` signals the controller,
  the record is `terminated` and the lease `released`;
- the REAL pinned engine (vllm 0.34.0) launched through the same controller on this GPU-less host:
  its real exit is recorded `failed` (`engine_exited`), the record closes and the lease is released.
  Serving on a real GPU is owed on real hardware (docs/certifications/gpu-owed.md).
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path[:0] = [str(ROOT), str(API_ROOT), str(ROOT / "tests" / "tasks")]

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.deploy.adapters.vllm_adapter import serving_config_compiler as sc  # noqa: E402

from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.auth.organization_workspace_schema import (  # noqa: E402
    APP_ROLE_NAME,
    Organization,
    Workspace,
)
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.projects.project_schema import Project  # noqa: E402
from app.serving import serving_deployment_store as store  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf1003p1_for_p2i", ROOT / "tests/tasks/test_ftf_1003_p1.py"
)
assert _spec is not None and _spec.loader is not None
p1: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf1003p1_for_p2i"] = p1
_spec.loader.exec_module(p1)

CID = "FTF-1003-P2-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
TABLE = "serving_deployments"
MIGRATION = ROOT / "apps/api/alembic/versions/0055_serving_deployments.py"
ACTOR = store.ServingDeploymentActor("worker", "vllm-serving-controller", "req-p2i")
HARNESS = ROOT / "tests" / "tasks" / "ftf_1003_serving_harness.py"
STAND_IN = ROOT / "tests" / "tasks" / "ftf_1003_stand_in_engine.py"
SERVING = {
    "served_model_name": "support-agent-v7",
    "max_model_len": 4096,
    "max_num_seqs": 16,
    "max_num_queued_reqs": 64,
    "max_request_bytes": 65536,
    "max_output_tokens": 512,
    "max_response_s": 120,
    "gpu_memory_utilization": 0.85,
    "dtype": "bfloat16",
    "tensor_parallel_size": 1,
    "seed": 7,
}


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"BLOCKED_EXTERNAL: {name} is not set -- this proof needs a live Postgres.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _alembic(args: list[str], database_url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": database_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )


def _parent_revision() -> str:
    for line in MIGRATION.read_text().splitlines():
        if line.startswith("down_revision = "):
            return line.split('"')[1]
    raise AssertionError("no down_revision")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def code_of(action: Any) -> str | None:
    try:
        action()
    except store.ServingDeploymentError as exc:
        return exc.code
    return None


def migration_and_catalog(migration_url: str, owner: Any) -> None:
    parent = _parent_revision()
    for args in (["upgrade", "head"], ["downgrade", parent], ["upgrade", "head"]):
        done = _alembic(args, migration_url)
        check(
            f"alembic {' '.join(args)} runs cleanly\n{done.stdout}\n{done.stderr}",
            done.returncode == 0,
        )
    heads = _alembic(["heads"], migration_url).stdout
    check(f"exactly one head ({heads!r})", heads.count("(head)") == 1)
    history = _alembic(["history"], migration_url).stdout
    check("0055_serving_deployments is on the chain", "0055_serving_deployments" in history)
    if FAILURES:
        return
    with owner.connect() as conn:
        flags = conn.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": TABLE},
        ).one()
        check("row-level security ENABLED and FORCED", flags[0] is True and flags[1] is True)
        policies = conn.execute(
            text("SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t"),
            {"t": TABLE},
        ).all()
        check(
            f"one tenant_isolation policy ({policies})",
            len(policies) == 1
            and policies[0][0] == "tenant_isolation"
            and policies[0][1] == "ALL"
            and "app.current_organization_id" in policies[0][2]
            and "organization_id" in policies[0][3],
        )
        for privilege, expected in (
            ("SELECT", True),
            ("INSERT", True),
            ("UPDATE", False),
            ("DELETE", False),
            ("TRUNCATE", False),
        ):
            got = conn.execute(
                text("SELECT has_table_privilege('sovra_app', :t, :p)"),
                {"t": TABLE, "p": privilege},
            ).scalar()
            check(f"sovra_app table-level {privilege} is {expected}", got is expected)
        columns = [
            r[0]
            for r in conn.execute(
                text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
                {"t": TABLE},
            )
        ]
        for column in columns:
            expected = column in {"state", "failure_code", "updated_at", "terminated_at"}
            got = conn.execute(
                text("SELECT has_column_privilege('sovra_app', :t, :c, 'UPDATE')"),
                {"t": TABLE, "c": column},
            ).scalar()
            check(f"sovra_app UPDATE({column}) is {expected}", got is expected)


def seed(owner: Any, fx: Any) -> dict[str, Any]:
    suffix = uuid.uuid4().hex[:8]
    digest = fx.artifact.registry_weights_digest
    ids: dict[str, Any] = {}
    with Session(owner) as s:
        orgs = [
            Organization(name=f"Acme {suffix}", slug=f"acme-p2-{suffix}"),
            Organization(name=f"Globex {suffix}", slug=f"globex-p2-{suffix}"),
        ]
        s.add_all(orgs)
        s.flush()
        projects = []
        for org in orgs:
            ws = Workspace(organization_id=org.id, name="Main", slug="main")
            s.add(ws)
            s.flush()
            for name in ("p", "q"):
                project = Project(
                    organization_id=org.id,
                    workspace_id=ws.id,
                    name=name,
                    project_type="generic_model_tuning",
                    status="active",
                    security_profile="standard",
                    row_version=1,
                    created_by="seed",
                )
                s.add(project)
                projects.append(project)
        s.flush()

        def artifact(org: Organization, **over: Any) -> TrainableArtifact:
            values: dict[str, Any] = dict(
                organization_id=org.id,
                display_name=f"a-{uuid.uuid4().hex[:6]}",
                source_type="local_filesystem",
                source_uri=fx.model_uri,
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
            values.update(over)
            row = TrainableArtifact(**values)
            s.add(row)
            s.flush()
            return row

        org1, org2 = orgs
        p1_, q1, p2_, _q2 = projects
        arts = {
            "ok": artifact(org1),
            "registered": artifact(org1, status="registered"),
            "s3": artifact(org1, source_type="private_s3", source_uri="s3://bucket/prefix/"),
            "org2": artifact(org2),
        }
        counter = [0]

        def version(
            org: Organization,
            project: Project,
            art: TrainableArtifact | None,
            *,
            kind: str = "full_weight",
            origin: str = "factory_trained",
            role: bool = True,
            digest_value: str | None = digest,
        ) -> uuid.UUID:
            counter[0] += 1
            vid = uuid.uuid4()
            s.execute(
                text(
                    "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
                    "trainable_artifact_id, weights_digest, base_model_revision, created_by, adapter_only, external_provider_model_ref) "
                    "VALUES (:id, :o, :p, :n, :k, :origin, :a, :d, :br, 'seed', :ad, :ref)"
                ),
                {
                    "id": str(vid),
                    "o": str(org.id),
                    "p": str(project.id),
                    "n": counter[0],
                    "k": kind,
                    "origin": origin,
                    "a": None if art is None else str(art.id),
                    "d": digest_value if art is not None else None,
                    "ad": kind == "adapter",
                    "ref": "provider/model" if kind == "endpoint" else None,
                    "br": None if kind == "endpoint" else "a1b2c3d4e5f6",
                },
            )
            if role:
                s.execute(
                    text(
                        "INSERT INTO model_role_assignments (organization_id, project_id, model_version_id, role, assigned_by, "
                        "request_id, idempotency_key, request_sha256) VALUES (:o, :p, :v, 'candidate', 'seed', 'r', :k, :h)"
                    ),
                    {
                        "o": str(org.id),
                        "p": str(project.id),
                        "v": str(vid),
                        "k": f"k-{vid}",
                        "h": "0" * 64,
                    },
                )
            return vid

        ids["org1"], ids["org2"] = org1.id, org2.id
        ids["p1"], ids["q1"], ids["p2"] = p1_.id, q1.id, p2_.id
        ids["approved"] = version(org1, p1_, arts["ok"])
        ids["no_role"] = version(org1, p1_, arts["ok"], role=False)
        ids["unvalidated"] = version(org1, p1_, arts["ok"], origin="imported_weights", role=False)
        ids["not_ready"] = version(org1, p1_, arts["registered"])
        ids["drift"] = version(org1, p1_, arts["ok"], digest_value="sha256:" + "0" * 64)
        ids["s3"] = version(org1, p1_, arts["s3"])
        ids["endpoint"] = version(
            org1, p1_, None, kind="endpoint", origin="external_endpoint", role=False
        )
        ids["org2_version"] = version(org2, p2_, arts["org2"])
        s.commit()
    return ids


def gate_and_record(factory: Any, owner: Any, ids: dict[str, Any]) -> None:
    ctx1, ctx2 = TenantContext(ids["org1"]), TenantContext(ids["org2"])

    def approve(ctx: TenantContext, project: uuid.UUID, version: uuid.UUID) -> str | None:
        with tenant_scoped_session_for(factory, ctx) as session:
            return code_of(lambda: store.approve_for_serving(session, ctx, project, version))

    check("gate: approved version passes", approve(ctx1, ids["p1"], ids["approved"]) is None)
    for name, code in (
        ("no_role", "model_version_not_approved"),
        ("unvalidated", "model_version_not_approved"),
        ("not_ready", "artifact_not_usable"),
        ("drift", "artifact_not_usable"),
        ("s3", "artifact_source_not_supported"),
        ("endpoint", "model_version_not_approved"),
    ):
        got = approve(ctx1, ids["p1"], ids[name])
        check(f"gate: {name} -> {code} (got {got})", got == code)
    check(
        "gate: another project's version = missing",
        approve(ctx1, ids["q1"], ids["approved"]) == "model_version_not_found",
    )
    check(
        "gate: another organization's version = missing",
        approve(ctx1, ids["p1"], ids["org2_version"]) == "model_version_not_found",
    )
    check(
        "gate: org2 cannot see org1's version",
        approve(ctx2, ids["p1"], ids["approved"]) == "model_version_not_found",
    )

    def fields(**over: Any) -> dict[str, Any]:
        values = {
            "project_id": ids["p1"],
            "model_version_id": ids["approved"],
            "deployment_key": "rec",
            "serving_provider": "local_nvidia",
            "serving_config_sha256": "b" * 64,
            "weights_digest": ids["digest"],
            "vllm_version": "0.34.0",
            "endpoint": "10.9.9.9:1",
            "health_endpoint": "10.9.9.9:2",
            "provider_ref": "lease-x",
        }
        values.update(over)
        return values

    with tenant_scoped_session_for(factory, ctx1) as session:
        row = store.create_deployment(session, ctx1, ACTOR, **fields())
        row_id = row.id
    with tenant_scoped_session_for(factory, ctx1) as session:
        check(
            "record: live key unique",
            code_of(
                lambda: store.create_deployment(
                    session, ctx1, ACTOR, **fields(endpoint="10.9.9.9:3")
                )
            )
            == "deployment_key_in_use",
        )
    with tenant_scoped_session_for(factory, ctx2) as session:
        check(
            "record: org2 cannot create for org1's version",
            code_of(
                lambda: store.create_deployment(session, ctx2, ACTOR, **fields(deployment_key="x"))
            )
            == "model_version_not_found",
        )
        check(
            "record: org2 cannot read org1's deployment",
            code_of(lambda: store.get_deployment(session, ctx2, ids["p1"], row_id))
            == "deployment_not_found",
        )
        check(
            "record: org2 sees no rows",
            session.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar() == 0,
        )
        version2 = ids["org2_version"]
        check(
            "record: the live endpoint is unique across tenants",
            code_of(
                lambda: store.create_deployment(
                    session,
                    ctx2,
                    ACTOR,
                    **fields(project_id=ids["p2"], model_version_id=version2, deployment_key="rec"),
                )
            )
            == "endpoint_in_use",
        )
    with tenant_scoped_session_for(factory, ctx1) as session:
        check(
            "record: another project = missing",
            code_of(lambda: store.get_deployment(session, ctx1, ids["q1"], row_id))
            == "deployment_not_found",
        )
        check(
            "record: starting -> ready",
            store.transition_deployment(
                session,
                ctx1,
                ACTOR,
                project_id=ids["p1"],
                deployment_id=row_id,
                observed="starting",
                state="ready",
            ).state
            == "ready",
        )
    with tenant_scoped_session_for(factory, ctx1) as session:
        check(
            "record: ready -> starting refused by the trigger",
            code_of(
                lambda: store.transition_deployment(
                    session,
                    ctx1,
                    ACTOR,
                    project_id=ids["p1"],
                    deployment_id=row_id,
                    observed="ready",
                    state="starting",
                )
            )
            == "transition_refused",
        )
    with tenant_scoped_session_for(factory, ctx1) as session:
        done = store.transition_deployment(
            session,
            ctx1,
            ACTOR,
            project_id=ids["p1"],
            deployment_id=row_id,
            observed="ready",
            state="terminated",
        )
        check(
            "record: terminated with a time",
            done.state == "terminated" and done.terminated_at is not None,
        )
    with tenant_scoped_session_for(factory, ctx1) as session:
        check(
            "record: terminated is final",
            code_of(
                lambda: store.transition_deployment(
                    session,
                    ctx1,
                    ACTOR,
                    project_id=ids["p1"],
                    deployment_id=row_id,
                    observed="terminated",
                    state="ready",
                )
            )
            == "transition_refused",
        )
    for label, sql in (
        ("identity UPDATE", f"UPDATE {TABLE} SET endpoint = 'x' WHERE id = :i"),
        ("DELETE", f"DELETE FROM {TABLE} WHERE id = :i"),
    ):
        try:
            with tenant_scoped_session_for(factory, ctx1) as session:
                session.execute(text(sql), {"i": str(row_id)})
            check(f"tamper as sovra_app: {label} refused", False)
        except Exception as exc:  # noqa: BLE001
            check(
                f"tamper as sovra_app: {label} refused (permission)",
                "permission denied" in str(exc),
            )
    for label, sql in (
        ("identity change", f"UPDATE {TABLE} SET endpoint = 'x' WHERE id = :i"),
        ("reactivate", f"UPDATE {TABLE} SET state = 'ready', terminated_at = NULL WHERE id = :i"),
    ):
        try:
            with owner.begin() as conn:
                conn.execute(text(sql), {"i": str(row_id)})
            check(f"tamper as owner: {label} refused", False)
        except Exception as exc:  # noqa: BLE001
            check(
                f"tamper as owner: {label} refused by the trigger",
                "serving_deployment_transition_refused" in str(exc),
            )
    try:
        with tenant_scoped_session_for(factory, ctx1) as session:
            session.execute(
                text(
                    f"INSERT INTO {TABLE} (organization_id, project_id, model_version_id, deployment_key, serving_provider, "
                    "serving_config_sha256, weights_digest, vllm_version, endpoint, health_endpoint, provider_ref, state, created_by) "
                    "VALUES (:o, :p, :v, 'forged', 'local_nvidia', :c, :d, '0.34.0', 'e9', 'h9', 'l9', 'starting', 'x')"
                ),
                {
                    "o": str(ids["org2"]),
                    "p": str(ids["p2"]),
                    "v": str(ids["org2_version"]),
                    "c": "b" * 64,
                    "d": ids["digest"],
                },
            )
        check("tamper: inserting a row for another organization is refused", False)
    except Exception as exc:  # noqa: BLE001
        check(
            "tamper: inserting a row for another organization is refused by row-level security",
            "row-level security" in str(exc),
        )


def run_cli(args: list[str], env: dict[str, str]) -> tuple[int, list[dict[str, Any]]]:
    done = subprocess.run(
        [sys.executable, "-m", "workers.deploy", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
    return done.returncode, lines


def lifecycle(owner: Any, ids: dict[str, Any], fx: Any, app_url: str) -> None:
    run_dir = fx.base / "run"
    run_dir.mkdir()
    port, health_port = free_port(), free_port()
    env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
        "SOVRA_SERVING_PORT": str(port),
        "SOVRA_SERVING_HEALTH_PORT": str(health_port),
        "SOVRA_SERVING_ENGINE_PORT": str(free_port()),
        "SOVRA_SERVING_API_KEY_REF": p1.SECRET_REF,
        "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
        "SOVRA_SERVING_RUN_DIR": str(run_dir),
        "SOVRA_SERVING_MIN_VRAM_GB": "8",
        "SOVRA_SERVING_PROBE_INTERVAL_S": "0.2",
        "SOVRA_SERVING_STOP_GRACE_S": "5",
        "SOVRA_SERVING_STARTUP_TIMEOUT_S": "300",
        "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
        "FTF1003_TEST_API_KEY": "sk-integration-key",
        "PYTHONPATH": f"{ROOT}{os.pathsep}{API_ROOT}",
    }
    config = fx.base / "serving.json"
    config.write_text(json.dumps(SERVING))
    org1, p1_ = str(ids["org1"]), str(ids["p1"])

    def start(key: str, engine: list[str] | None, **ports: str) -> subprocess.Popen[str]:
        penv = {**env, **ports}
        if engine is not None:
            penv["FTF1003_ENGINE_COMMAND"] = json.dumps(engine)
        return subprocess.Popen(
            [
                sys.executable,
                str(HARNESS),
                "serving",
                "start",
                "--organization-id",
                org1,
                "--project-id",
                p1_,
                "--model-version-id",
                str(ids["approved"]),
                "--deployment-key",
                key,
                "--config",
                str(config),
                "--min-free-storage-gb",
                "1",
            ],
            cwd=str(ROOT),
            env=penv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def wait_state(key: str, states: set[str], timeout: float) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with owner.connect() as conn:
                row = conn.execute(
                    text(
                        f"SELECT id, state, failure_code, provider_ref FROM {TABLE} WHERE deployment_key = :k ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"k": key},
                ).first()
            if row is not None and row[1] in states:
                return row
            time.sleep(0.2)
        return None

    # 1. the stand-in engine: ready from the real probe, status, health, cross-tenant, stop
    proc = start("integration-standin", [sys.executable, str(STAND_IN), "serve"])
    row = wait_state("integration-standin", {"ready"}, 120)
    check("lifecycle: the record reaches ready from the real probe", row is not None)
    if row is not None:
        ids_args = ["--project-id", p1_, "--deployment-id", str(row[0])]
        rc, out = run_cli(["serving", "status", "--organization-id", org1, *ids_args], env)
        check(
            f"lifecycle: status ready ({rc} {out})",
            rc == 0
            and out[-1]["observed_state"] == "ready"
            and out[-1]["deployment"]["state"] == "ready",
        )
        rc, out = run_cli(["serving", "health", "--organization-id", org1, *ids_args], env)
        check(
            f"lifecycle: health live and ready ({out})",
            rc == 0 and out[-1]["live"] is True and out[-1]["ready"] is True,
        )
        # review probe A: a second start with the same key while it is live is refused and the
        # live deployment's lease stays active
        again = start(
            "integration-standin",
            [sys.executable, str(STAND_IN), "serve"],
            SOVRA_SERVING_PORT=str(free_port()),
            SOVRA_SERVING_HEALTH_PORT=str(free_port()),
            SOVRA_SERVING_ENGINE_PORT=str(free_port()),
        )
        output, _ = again.communicate(timeout=120)
        last = json.loads(output.splitlines()[-1])
        with owner.connect() as conn:
            lease_now = conn.execute(
                text("SELECT state FROM compute_device_leases WHERE id = :i"), {"i": row[3]}
            ).scalar()
        check(
            f"review A: same key while live -> REFUSED deployment_key_in_use, lease still active ({last} {lease_now})",
            again.returncode == 3
            and last.get("code") == "deployment_key_in_use"
            and lease_now == "active",
        )
        # review probe B: another key on this deployment's health port starts nothing and status
        # never borrows another controller's readiness
        clash = start(
            "integration-clash",
            [sys.executable, str(STAND_IN), "serve"],
            SOVRA_SERVING_PORT=str(free_port()),
            SOVRA_SERVING_HEALTH_PORT=str(health_port),
            SOVRA_SERVING_ENGINE_PORT=str(free_port()),
        )
        output, _ = clash.communicate(timeout=120)
        last = json.loads(output.splitlines()[-1])
        with owner.connect() as conn:
            clash_rows = conn.execute(
                text(f"SELECT count(*) FROM {TABLE} WHERE deployment_key = 'integration-clash'")
            ).scalar()
        check(
            f"review B: health port in use -> REFUSED health_port_unavailable, no record ({last} {clash_rows})",
            clash.returncode == 3
            and last.get("code") == "health_port_unavailable"
            and clash_rows == 0,
        )
        for command in ("status", "health", "stop"):
            rc, out = run_cli(
                ["serving", command, "--organization-id", str(ids["org2"]), *ids_args], env
            )
            check(
                f"lifecycle: org2 {command} = deployment_not_found ({rc} {out})",
                rc == 3 and out[-1]["code"] == "deployment_not_found",
            )
        rc, out = run_cli(["serving", "stop", "--organization-id", org1, *ids_args], env)
        check(
            f"lifecycle: stop -> TERMINATED ({rc} {out})",
            rc == 0 and out[-1]["status"] == "TERMINATED",
        )
        output, _ = proc.communicate(timeout=60)
        check(
            f"lifecycle: the controller exits 0 after stop ({proc.returncode})",
            proc.returncode == 0,
        )
        docs = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        # the merged stream also carries the FTF-0903 span/log evidence lines (FTF-1003-P3)
        telemetry = {"span", "log", "workflow"}
        events = [d["event"] for d in docs if "event" in d and d["event"] not in telemetry]
        check(f"lifecycle: events {events}", events == ["starting", "ready", "terminated"])
        evidence = [d["message_code"] for d in docs if d.get("event") == "log"]
        check(
            f"lifecycle: transition evidence logged ({evidence})",
            evidence[:3] == ["deployment_starting", "deployment_ready", "deployment_terminated"],
        )
        with owner.connect() as conn:
            lease = conn.execute(
                text("SELECT state FROM compute_device_leases WHERE id = :i"), {"i": row[3]}
            ).scalar()
            final = conn.execute(
                text(f"SELECT state, failure_code FROM {TABLE} WHERE id = :i"), {"i": row[0]}
            ).one()
        check(f"lifecycle: lease released ({lease})", lease == "released")
        check(
            f"lifecycle: record terminated ({final})", final[0] == "terminated" and final[1] is None
        )
    else:
        proc.kill()
        print(proc.communicate()[0][-3000:])

    # 2. the REAL pinned engine on this GPU-less host
    check("real engine: the pinned engine environment is installed", sc.ENGINE_PYTHON.is_file())
    proc = start("integration-real", None)
    output, _ = proc.communicate(timeout=600)
    result = json.loads(output.splitlines()[-1]) if output.strip() else {}
    check(
        f"real engine: FAILED engine_exited ({proc.returncode} {result.get('status')} {result.get('code')})",
        proc.returncode == 3
        and result.get("status") == "FAILED"
        and result.get("code") == "engine_exited",
    )
    row = wait_state("integration-real", {"terminated"}, 10)
    check(
        "real engine: the record is terminated with engine_exited",
        row is not None and row[2] == "engine_exited",
    )
    if row is not None:
        with owner.connect() as conn:
            lease = conn.execute(
                text("SELECT state FROM compute_device_leases WHERE id = :i"), {"i": row[3]}
            ).scalar()
        check("real engine: lease released", lease == "released")
        log = next(run_dir.glob(f"{row[0]}/engine.log"), None)
        tail = log.read_text()[-4000:] if log else ""
        check(
            "real engine: vLLM itself refused to start without a GPU device",
            "Failed to infer device type" in tail or "CUDA" in tail or "device" in tail,
        )
        print(f"{CID} real engine exit (tail): {tail[-300:]!r}")

    # 3. FTF-0802-F1: the release is a kill-and-verify terminate bound to the lease's holder and
    # epoch. A compute process still on the leased device (simulated nvidia-smi) keeps the lease
    # held on this database: the engine is stopped, the outcome is FAILED lease_release_failed.
    # Once the device is free the operator's bound release frees it, so nothing stays leased for
    # the next proof in this job.
    busy_env = {"FTF1003_COMPUTE_APPS": "GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789ab, 4242\n"}
    proc = start("integration-busy", [sys.executable, str(STAND_IN), "exit"], **busy_env)
    output, _ = proc.communicate(timeout=120)
    result = json.loads(output.splitlines()[-1]) if output.strip() else {}
    check(
        f"busy device: FAILED lease_release_failed ({proc.returncode} {result.get('status')} {result.get('code')})",
        proc.returncode == 3
        and result.get("status") == "FAILED"
        and result.get("code") == "lease_release_failed",
    )
    row = wait_state("integration-busy", {"failed"}, 10)
    check(
        f"busy device: the record stays failed with engine_exited ({row})",
        row is not None and row[2] == "engine_exited",
    )
    if row is not None:
        with owner.connect() as conn:
            lease = conn.execute(
                text(
                    "SELECT state, holder_ref, fencing_epoch FROM compute_device_leases WHERE id = :i"
                ),
                {"i": row[3]},
            ).one()
        check(
            f"busy device: the lease stays active at its holder and epoch ({tuple(lease)})",
            lease[0] == "active"
            and lease[1] == f"serving:{p1_}:integration-busy"
            and isinstance(lease[2], int)
            and lease[2] >= 1,
        )
        # The device is free again: the operator's bound release (holder + epoch) frees it, so
        # the next proof in this job (the OpenBao key) finds the simulated GPU unleased.
        from sqlalchemy.orm import sessionmaker
        from workers.training.device_lease_binding import SqlLeaseStore

        leases = SqlLeaseStore(
            sessionmaker(bind=create_engine(env["SOVRA_DATABASE_URL"])),
            ids["org1"],
            request_id="req-1003-busy-cleanup",
        )
        released, _ = leases.release(
            uuid.UUID(str(row[3])), holder_ref=lease[1], fencing_epoch=lease[2]
        )
        check(
            f"busy device: once free, the bound release frees the lease ({released.state})",
            released.state == "released",
        )


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    owner = create_engine(migration_url)
    migration_and_catalog(migration_url, owner)
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    app_url = _app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url))
    fx = p1.Fixture()
    try:
        ids = seed(owner, fx)
        ids["digest"] = fx.artifact.registry_weights_digest
        gate_and_record(factory, owner, ids)
        lifecycle(owner, ids, fx, app_url)
    finally:
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
