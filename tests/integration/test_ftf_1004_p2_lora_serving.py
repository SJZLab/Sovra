#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,union-attr,index,misc,assignment"
# ruff: noqa: E501
"""FTF-1004-P2 real proof: LoRA adapters served by the real serving controller entry, with the
adapter approval gate read from a live PostgreSQL 16 as `sovra_app` (row-level security on).

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
  uv run --no-sync python3 tests/integration/test_ftf_1004_p2_lora_serving.py

- the REAL adapter gate (`approve_adapter_for_serving` through `SqlServingStore`, as `sovra_app`):
  an approved adapter version of the served project passes with its base's recorded digest; a
  missing id, another project's, another organization's (in both directions), one with no role,
  a revoked role, not validated, an artifact that is not ready or not local, a base version given
  as an adapter and an adapter with no recorded base are ONE answer, `adapter_not_approved`;
- the REAL entry (`python -m workers.deploy serving start`, through
  tests/tasks/ftf_1003_serving_harness.py: the simulated GPU host only) with two adapters reaches
  `ready` from the real adapter probe; the serving address lists the base and both adapters under
  it; each route answers as the files of exactly its own version; `stop` closes the record and
  releases the lease;
- negative acceptance, live: wrong rank, wrong base, wrong template, a cross-tenant adapter, an
  unapproved adapter and a drifted adapter each end REFUSED with no deployment record and no
  lease; an engine that does not apply the adapters never reads ready.

The engine is the STAND-IN (tests/tasks/ftf_1003_stand_in_engine.py): it routes each adapter name
to the directory it was given and answers with a text derived from that directory's bytes. It
applies no weights. Only the pinned vLLM on a GPU can show that an adapter is loaded onto the
base and changes its output (owed: tests/integration/test_ftf_1004_p2_real_gpu.py). In CI the
compiled `--lora-modules` arguments are accepted by the pinned release's own parser (the engine
identity check runs for real); on a host without the engine environment set
FTF1003_NO_ENGINE_IDENTITY=1.

NOT proven anywhere: that a route's output equals an approved reference output (nothing stores
one; follow-up FTF-1004-F1).
"""

from __future__ import annotations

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

from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.serving import serving_deployment_store as store  # noqa: E402


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2i = _load("ftf1003p2i_for_1004", "tests/integration/test_ftf_1003_p2_serving.py")
t1004 = _load("ftf1004_for_p2i", "tests/tasks/test_ftf_1004.py")
p1 = p2i.p1

CID = "FTF-1004-P2-INTEGRATION"
FAILURES: list[str] = []
CHECKS = [0]
KEY = "sk-integration-key"
BASE = "support-agent-v7"


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def adapter_files(fx: Any, uri: str, rank: int = 8, **extra: Any) -> None:
    config = extra.pop("config", {})
    fx.write(uri, {**t1004.Fixture.adapter_files(rank, **config), **extra})


def seed_adapters(owner: Any, fx: Any, ids: dict[str, Any]) -> None:
    """Adapter versions as rows, each with its own artifact row; `factory_trained` versions are
    validated by origin (model_role_crud.is_validated), an `imported_adapter` with no succeeded
    import job is not."""
    adapter_files(fx, "adapters/tone", 8)
    adapter_files(fx, "adapters/billing", 16)
    adapter_files(fx, "adapters/org2-tone", 8, config={"lora_alpha": 2})
    fx.write(
        "adapters/rank",
        {**t1004.Fixture.adapter_files(8), "adapter_model.safetensors": t1004.lora_weights(16)},
    )
    adapter_files(
        fx,
        "adapters/template",
        8,
        **{"tokenizer_config.json": json.dumps({"chat_template": "{{ other }}"})},
    )
    adapter_files(fx, "adapters/drift", 8, config={"lora_alpha": 4})
    counter = [1000]
    with Session(owner) as s:

        def add(
            name: str,
            uri: str,
            *,
            org: Any = ids["org1"],
            project: Any = ids["p1"],
            parent: Any = ids["approved"],
            origin: str = "factory_trained",
            role: bool = True,
            status: str = "ready",
            source_type: str = "local_filesystem",
        ) -> None:
            digest = fx.digest(uri)
            artifact = TrainableArtifact(
                organization_id=org,
                display_name=f"adapter-{uuid.uuid4().hex[:6]}",
                source_type=source_type,
                source_uri=uri if source_type == "local_filesystem" else "s3://bucket/adapter/",
                model_family="llama",
                base_model_revision="a1b2c3d4e5f6",
                weights_digest=digest,
                license_id="apache-2.0",
                license_accepted_by="seed",
                license_accepted_at=datetime.now(UTC),
                trust_remote_code_allowed=False,
                required_python_packages_json=[],
                minimum_gpu_profile_json={},
                status=status,
            )
            s.add(artifact)
            s.flush()
            counter[0] += 1
            vid = uuid.uuid4()
            s.execute(
                text(
                    "INSERT INTO model_versions (id, organization_id, project_id, version_number, import_kind, origin, "
                    "trainable_artifact_id, weights_digest, base_model_revision, created_by, adapter_only, parent_model_version_id) "
                    "VALUES (:id, :o, :p, :n, 'adapter', :origin, :a, :d, 'a1b2c3d4e5f6', 'seed', true, :parent)"
                ),
                {
                    "id": str(vid),
                    "o": str(org),
                    "p": str(project),
                    "n": counter[0],
                    "origin": origin,
                    "a": str(artifact.id),
                    "d": digest,
                    "parent": None if parent is None else str(parent),
                },
            )
            if role:
                s.execute(
                    text(
                        "INSERT INTO model_role_assignments (organization_id, project_id, model_version_id, role, assigned_by, "
                        "request_id, idempotency_key, request_sha256) VALUES (:o, :p, :v, 'candidate', 'seed', 'r', :k, :h)"
                    ),
                    {
                        "o": str(org),
                        "p": str(project),
                        "v": str(vid),
                        "k": f"k-{vid}",
                        "h": "0" * 64,
                    },
                )
            ids[name] = vid

        add("tone", "adapters/tone")
        add("billing", "adapters/billing")
        add("other_project", "adapters/tone", project=ids["q1"], parent=None)
        add(
            "org2_adapter",
            "adapters/org2-tone",
            org=ids["org2"],
            project=ids["p2"],
            parent=ids["org2_version"],
        )
        add("no_role", "adapters/tone", role=False)
        add("revoked", "adapters/tone")
        add("unvalidated", "adapters/tone", origin="imported_adapter", role=False)
        add("not_ready", "adapters/tone", status="registered")
        add("s3", "adapters/tone", source_type="private_s3")
        add("no_parent", "adapters/tone", parent=None)
        add("other_base", "adapters/tone", parent=ids["drift"])
        add("rank", "adapters/rank")
        add("template", "adapters/template")
        add("drifted", "adapters/drift")
        s.execute(
            text(
                "UPDATE model_role_assignments SET revoked_at = now(), revoked_by = 'seed', "
                "revoke_reason_code = 'superseded' WHERE model_version_id = :v"
            ),
            {"v": str(ids["revoked"])},
        )
        s.commit()
    # the drifted adapter: its files change after the registry recorded their digest
    (fx.root / "adapters/drift/adapter_model.safetensors").write_bytes(
        t1004.lora_weights(8) + b"changed after approval"
    )


def gate(factory: Any, fx: Any, ids: dict[str, Any]) -> None:
    org1 = binding.SqlServingStore(factory, ids["org1"], request_id="ftf1004p2")
    org2 = binding.SqlServingStore(factory, ids["org2"], request_id="ftf1004p2")
    approved = org1.approve_adapter(ids["p1"], ids["tone"])
    check(
        f"gate: an approved adapter passes with its own digest and its base's recorded digest ({approved})",
        approved.model_version_id == str(ids["tone"])
        and approved.project_id == str(ids["p1"])
        and approved.organization_id == str(ids["org1"])
        and approved.source_uri == "adapters/tone"
        and approved.weights_digest == fx.digest("adapters/tone")
        and approved.base_weights_digest == fx.artifact.registry_weights_digest,
    )
    other = org1.approve_adapter(ids["p1"], ids["other_base"])
    check(
        "gate: an adapter of another base carries THAT base's digest (the compile refuses it)",
        other.base_weights_digest == "sha256:" + "0" * 64,
    )
    for label, target, project, version in (
        ("an id that does not exist", org1, ids["p1"], uuid.uuid4()),
        ("another project's adapter", org1, ids["p1"], ids["other_project"]),
        ("another organization's adapter", org1, ids["p1"], ids["org2_adapter"]),
        ("this organization's adapter read by another organization", org2, ids["p2"], ids["tone"]),
        (
            "this organization's adapter, another organization, the adapter's own project",
            org2,
            ids["p1"],
            ids["tone"],
        ),
        ("an adapter with no role", org1, ids["p1"], ids["no_role"]),
        ("an adapter whose role was revoked", org1, ids["p1"], ids["revoked"]),
        ("an adapter that is not validated", org1, ids["p1"], ids["unvalidated"]),
        ("an adapter whose artifact is not ready", org1, ids["p1"], ids["not_ready"]),
        ("an adapter that is not on a local path", org1, ids["p1"], ids["s3"]),
        ("an adapter with no recorded base", org1, ids["p1"], ids["no_parent"]),
        ("a base version given as an adapter", org1, ids["p1"], ids["approved"]),
    ):
        code = p2i.code_of(lambda t=target, p=project, v=version: t.approve_adapter(p, v))
        check(f"gate: {label} -> adapter_not_approved ({code})", code == "adapter_not_approved")
    check(
        "gate: an adapter version is never the served base (not_weight_backed)",
        p2i.code_of(lambda: org1.approve(ids["p1"], ids["tone"])) == "not_weight_backed",
    )
    check(
        "gate: the role of the org2 adapter is real (org2 itself may serve it)",
        org2.approve_adapter(ids["p2"], ids["org2_adapter"]).model_version_id
        == str(ids["org2_adapter"]),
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


def chat(port: int, route: str) -> tuple[int, Any]:
    status, answer = call(
        port,
        "/v1/chat/completions",
        {
            "model": route,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 8,
            "temperature": 0,
        },
    )
    if status != 200 or not isinstance(answer, dict):
        return status, None
    return status, answer["choices"][0]["message"]["content"]


def live(owner: Any, ids: dict[str, Any], fx: Any, app_url: str) -> None:
    run_dir = fx.base / "run-lora"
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

    def start(key: str, versions: dict[str, Any], mode: str = "serve", **over: str) -> Any:
        config = fx.base / f"serving-{key}.json"
        config.write_text(
            json.dumps(
                {
                    **p2i.SERVING,
                    "adapters": list(versions),
                    "max_lora_rank": 16,
                    "adapter_versions": {name: str(v) for name, v in versions.items()},
                }
            )
        )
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
                str(ids["approved"]),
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

    # 1. two approved adapters: ready from the real adapter probe, each route its own files
    proc = start("lora-live", {"tone": ids["tone"], "billing": ids["billing"]})
    row = wait_state("lora-live", {"ready"}, 180)
    check(
        "live: the record reaches ready with two adapters (the real adapter probe)", row is not None
    )
    if row is None:
        proc.kill()
        print(proc.communicate()[0][-3000:])
        return
    status, listing = call(port, "/v1/models")
    listed = {m["id"]: m.get("parent") for m in (listing or {}).get("data", [])}
    check(
        f"live: the serving address lists the base and both adapters under it ({listed})",
        status == 200 and listed == {BASE: None, "tone": BASE, "billing": BASE},
    )
    answers = {route: chat(port, route) for route in (BASE, "tone", "billing")}
    check(
        f"live: each route answers, all three differently ({answers})",
        all(s == 200 for s, _ in answers.values()) and len({t for _, t in answers.values()}) == 3,
    )
    record = json.loads((run_dir / str(row[0]) / "stand-in-record.json").read_text())
    argv = record["argv"]
    at = argv.index("--lora-modules")
    check(
        f"live: each route was compiled to the directory of exactly its version ({argv[at + 1 : at + 3]})",
        argv[at + 1 : at + 3]
        == [f"tone={fx.root / 'adapters/tone'}", f"billing={fx.root / 'adapters/billing'}"],
    )
    check("live: an undeclared route does not exist", chat(port, "ghost")[0] != 200)
    ids_args = ["--project-id", project, "--deployment-id", str(row[0])]
    rc, out = p2i.run_cli(["serving", "status", "--organization-id", org1, *ids_args], env)
    check(
        f"live: status ready ({rc})",
        rc == 0 and out[-1]["observed_state"] == "ready",
    )
    rc, out = p2i.run_cli(["serving", "stop", "--organization-id", org1, *ids_args], env)
    check(
        f"live: stop -> TERMINATED ({rc} {out[-1:]})", rc == 0 and out[-1]["status"] == "TERMINATED"
    )
    proc.communicate(timeout=60)
    with owner.connect() as conn:
        lease = conn.execute(
            text("SELECT state FROM compute_device_leases WHERE id = :i"), {"i": row[3]}
        ).scalar()
    final = row_of("lora-live")
    check(
        f"live: the record is terminated and the lease released ({final[1]} {lease})",
        proc.returncode == 0
        and final[1] == "terminated"
        and final[2] is None
        and lease == "released",
    )

    # 2. negative acceptance: none of these produces a record, a lease or a ready endpoint
    for key, versions, code in (
        ("n-rank", {"tone": ids["rank"]}, "adapter_rank_mismatch"),
        ("n-base", {"tone": ids["other_base"]}, "adapter_not_approved"),
        ("n-template", {"tone": ids["template"]}, "adapter_template_mismatch"),
        ("n-tenant", {"tone": ids["org2_adapter"]}, "adapter_not_approved"),
        ("n-guess", {"tone": uuid.uuid4()}, "adapter_not_approved"),
        ("n-revoked", {"tone": ids["revoked"]}, "adapter_not_approved"),
        ("n-unvalidated", {"tone": ids["unvalidated"]}, "adapter_not_approved"),
        ("n-drift", {"tone": ids["drifted"]}, "artifact_digest_mismatch"),
        ("n-alias", {"tone": ids["tone"], "tone2": ids["tone"]}, "adapter_not_approved"),
    ):
        refused = start(key, versions)
        output, _ = refused.communicate(timeout=120)
        docs = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        last = next((d for d in reversed(docs) if "status" in d), {})
        check(
            f"negative {key}: REFUSED {code}, exit 3, no record, no lease ({refused.returncode} {last.get('status')} {last.get('code')})",
            refused.returncode == 3
            and (last.get("status"), last.get("code")) == ("REFUSED", code)
            and row_of(key) is None
            and leases() == 0,
        )

    # 3. an engine that does not apply the adapters never reads ready
    ignored = start(
        "n-ignored",
        {"tone": ids["tone"], "billing": ids["billing"]},
        mode="lora_ignored",
        SOVRA_SERVING_STARTUP_TIMEOUT_S="3",
    )
    output, _ = ignored.communicate(timeout=180)
    final = row_of("n-ignored")
    events = [json.loads(line).get("event") for line in output.splitlines() if line.startswith("{")]
    check(
        f"negative n-ignored: adapters not applied -> never ready, failed startup_timeout, closed ({ignored.returncode} {final})",
        ignored.returncode != 0
        and final is not None
        and (final[1], final[2]) == ("terminated", "startup_timeout")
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
        ids = p2i.seed(owner, fx)
        seed_adapters(owner, fx, ids)
        gate(factory, fx, ids)
        live(owner, ids, fx, app_url)
    finally:
        fx.close()
    assert store.ERROR_CODES  # the store module is the one the binding uses
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
