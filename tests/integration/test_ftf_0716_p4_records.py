#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
"""FTF-0716-P4 -- the adapter reload record (migration 0075), on real PostgreSQL 16 and a real
adapter: the pinned Axolotl trains a LoRA adapter on CPU, FTF-0715 packages it into the real
SeaweedFS S3 API and registers it as `sovra_app`, FTF-0716-P1 materialises it, then:

  - W1 `training-job reload-probe` (the worker's entry point) writes ONE `smoke_passed` record with
    the change it measured, both answers' sha256 and the adapted answer's ids, bound to the adapter
    and base versions and digests, the probe and the `cpu-peft` profile, not simulated;
  - W2 `training-job reload-status` reads it: SMOKE_PASSED, "not_a_qualification";
  - A append-only: as `sovra_app`, UPDATE and DELETE are refused (no grant); as the table owner the
    trigger refuses both too;
  - C the database refuses a record that is not this binding's (another digest, a base that is not
    the adapter's parent, a version that is not an adapter), a qualification status, a pass with no
    change / a non-finite change / no answers, and a failure without its code;
  - N newest decides: a later `smoke_failed` makes the status `latest_reload_failed` although a pass
    is older; a later pass restores it; a later simulated pass is `reload_record_simulated`; a
    record of another profile is not read in place of this one;
  - T another organization sees none of the records, cannot write one into this organization, and
    reads `not_a_factory_adapter` for the version;
  - D the downgrade refuses while records exist.

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD and Docker (SeaweedFS).
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0716_p4_records.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # helpers only; its suites do not run
    return module


p2r: Any = _load("ftf_0716_p2_reload", HERE / "test_ftf_0716_p2_reload.py")
reg = p2r.reg

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import adapter_reload_probe as arp  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402

CID = "FTF-0716-P4"
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def run_cli(argv: list[str], env: dict[str, str]) -> tuple[int, dict[str, Any]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv, env=env)
    lines = [line for line in out.getvalue().splitlines() if line.startswith("{")]
    return code, json.loads(lines[-1]) if lines else {}


def main() -> None:
    migration_url = reg._required_env("SOVRA_DATABASE_URL")
    app_password = reg._required_env("SOVRA_APP_DB_PASSWORD")
    done = reg._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    world = p2r.real_world()  # the P2 proof's world: real training, package, registry, copy
    try:
        _proof(migration_url, app_password, world)
    finally:
        shutil.rmtree(world.root, ignore_errors=True)
    if FAILURES:
        print(f"{CID} records real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} records real proof: all {CHECKS[0]} checks passed")


def _proof(migration_url: str, app_password: str, world: Any) -> None:
    owner = create_engine(migration_url)
    app_url = reg._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    org, project, version, base_version = (
        world.org,
        world.project,
        world.version,
        world.base_version,
    )
    env = {"SOVRA_DATABASE_URL": app_url, "SOVRA_SERVING_APPROVED_ROOTS": str(world.root)}
    ids = [
        "--organization-id",
        str(org),
        "--project-id",
        str(project),
        "--model-version-id",
        str(version),
    ]
    code, probed = run_cli(["training-job", "reload-probe", *ids], env)
    rows = records(owner, version)
    row = rows[0] if len(rows) == 1 else {}
    check(
        f"W1 reload-probe writes one smoke_passed record ({code}, {len(rows)} rows)",
        code == cli.EXIT_SUPPORTED and len(rows) == 1 and row.get("status") == "smoke_passed",
    )
    check(
        "W1 the record binds the answer to both versions and digests, the probe and the profile, not simulated",
        row.get("model_version_id") == version
        and row.get("base_model_version_id") == base_version
        and row.get("adapter_weights_digest")
        == probed.get("adapter_weights_digest")
        == world.adapter_digest
        and row.get("base_weights_digest") == world.base_digest
        and row.get("probe_prompt_sha256") == arp.PROBE_PROMPT_SHA256
        and row.get("decoding_sha256") == arp.DECODING_SHA256
        and row.get("serving_profile") == "cpu-peft"
        and row.get("simulated") is False
        and row.get("created_by") == "training-worker",
    )
    check(
        f"W1 the change it measured, both answers and the adapted ids are recorded ({row.get('max_logit_delta')})",
        row.get("max_logit_delta") == probed.get("max_logit_delta")
        and isinstance(row.get("max_logit_delta"), float)
        and row["max_logit_delta"] > 0
        and row.get("answer_sha256") == probed.get("answer_sha256")
        and row.get("base_answer_sha256") == probed.get("base_answer_sha256")
        and isinstance(row.get("answer_token_ids"), list)
        and 0 < len(row["answer_token_ids"]) <= 16
        and row.get("failure_code") is None,
    )

    def status() -> dict[str, Any]:
        return run_cli(["training-job", "reload-status", *ids], env)[1]

    got = status()
    check(
        f"W2 reload-status: SMOKE_PASSED, never a qualification ({got})",
        got.get("status") == "SMOKE_PASSED"
        and got.get("qualification") == "not_a_qualification"
        and got.get("record_id") == str(row.get("id"))
        and got.get("max_logit_delta") == row.get("max_logit_delta"),
    )
    append_only(owner, factory, org, row)
    constraints(factory, org, row, owner)
    newest(factory, org, row, status)
    tenants(owner, factory, org, row, env, ids)
    downgrade(migration_url)


def records(owner: Any, version: uuid.UUID) -> list[dict[str, Any]]:
    with owner.connect() as conn:
        return [
            dict(r._mapping)
            for r in conn.execute(
                text(
                    "SELECT * FROM adapter_reload_records WHERE model_version_id = :v ORDER BY seq"
                ),
                {"v": version},
            )
        ]


def refused(action: Any) -> str:
    try:
        action()
    except DBAPIError as exc:
        return str(exc.orig).splitlines()[0]
    return "accepted"


def as_app(factory: Any, org: uuid.UUID, sql: str, params: dict[str, Any]) -> None:
    with tenant_scoped_session_for(factory, TenantContext(organization_id=org)) as session:
        session.execute(text(sql), params)


def as_owner(owner: Any, sql: str, params: dict[str, Any]) -> None:
    with owner.begin() as conn:
        conn.execute(text(sql), params)


def append_only(owner: Any, factory: Any, org: uuid.UUID, row: dict[str, Any]) -> None:
    for label, sql in (
        (
            "UPDATE",
            "UPDATE adapter_reload_records SET status = 'smoke_failed', failure_code = 'x' WHERE id = :i",
        ),
        ("DELETE", "DELETE FROM adapter_reload_records WHERE id = :i"),
    ):
        app = refused(lambda s=sql: as_app(factory, org, s, {"i": row["id"]}))
        own = refused(lambda s=sql: as_owner(owner, s, {"i": row["id"]}))
        check(
            f"A {label} is refused as sovra_app (no grant) and as the owner (the trigger) ({app} / {own})",
            "permission denied" in app and "adapter_reload_record_append_only" in own,
        )


def insert(factory: Any, org: uuid.UUID, row: dict[str, Any], **over: Any) -> None:
    fields = {
        k: row[k]
        for k in (
            "project_id", "model_version_id", "base_model_version_id", "adapter_weights_digest",
            "base_weights_digest", "probe_prompt_sha256", "decoding_sha256", "serving_profile",
            "simulated", "status", "failure_code", "max_logit_delta", "answer_sha256",
            "base_answer_sha256", "created_by",
        )
    }  # fmt: skip
    fields["answer_token_ids"] = json.dumps(row["answer_token_ids"])
    fields.update(over)
    fields["organization_id"] = over.get("organization_id", org)
    columns = ", ".join(fields)
    values = ", ".join(
        f"CAST(:{k} AS jsonb)" if k == "answer_token_ids" else f":{k}" for k in fields
    )
    as_app(
        factory, org, f"INSERT INTO adapter_reload_records ({columns}) VALUES ({values})", fields
    )


def other_project(owner: Any, org: uuid.UUID) -> uuid.UUID:
    """Another project of the SAME organization, where the adapter and its base are not."""
    from sqlalchemy.orm import Session

    from app.auth.organization_workspace_schema import Workspace
    from app.projects.project_schema import Project

    with Session(owner) as session:
        workspace = session.query(Workspace).filter_by(organization_id=org).first()
        assert workspace is not None
        project = Project(
            organization_id=org, workspace_id=workspace.id, name=f"q-{uuid.uuid4().hex[:8]}",
            project_type="agentic_product", status="active", security_profile="standard",
            row_version=1, created_by="seed",
        )  # fmt: skip
        session.add(project)
        session.commit()
        return project.id


def constraints(factory: Any, org: uuid.UUID, row: dict[str, Any], owner: Any) -> None:
    sibling = other_project(owner, org)
    got = refused(lambda: insert(factory, org, row, project_id=sibling))
    check(
        f"C a record filed under another project of the same organization is refused ({got[:90]})",
        "adapter_reload_record_binding_mismatch" in got,
    )
    mismatch = "adapter_reload_record_binding_mismatch"
    for label, over, expected in (
        ("another adapter digest", {"adapter_weights_digest": "sha256:" + "1" * 64}, mismatch),
        ("another base digest", {"base_weights_digest": "sha256:" + "2" * 64}, mismatch),
        (
            "a base that is not the adapter's parent",
            {"base_model_version_id": row["model_version_id"]},
            mismatch,
        ),
        (
            "a version that is not an adapter",
            {"model_version_id": row["base_model_version_id"]},
            mismatch,
        ),
        ("a qualification status", {"status": "qualified"}, "ck_adapter_reload_records_status"),
        ("a pass with no change", {"max_logit_delta": 0.0}, "ck_adapter_reload_records_passed"),
        (
            "a pass with an infinite change",
            {"max_logit_delta": float("inf")},
            "ck_adapter_reload_records_passed",
        ),
        (
            "a pass with no change recorded",
            {"max_logit_delta": None},
            "ck_adapter_reload_records_passed",
        ),
        ("a pass with no answer", {"answer_sha256": None}, "ck_adapter_reload_records_passed"),
        (
            "a failure without its code",
            {"status": "smoke_failed"},
            "ck_adapter_reload_records_failure",
        ),
        (
            "a pass with a failure code",
            {"failure_code": "adapter_not_applied"},
            "ck_adapter_reload_records_failure",
        ),
        (
            "a profile that is not a name",
            {"serving_profile": "CPU PEFT"},
            "ck_adapter_reload_records_identity",
        ),
        (
            "a failure carrying answers",
            {"status": "smoke_failed", "failure_code": "reload_failed"},
            "ck_adapter_reload_records_failed",
        ),
        ("a blank writer", {"created_by": ""}, "ck_adapter_reload_records_actor"),
    ):
        got = refused(lambda o=over: insert(factory, org, row, **o))
        check(f"C {label} is refused by the database ({got[:90]})", expected in got)


def newest(factory: Any, org: uuid.UUID, row: dict[str, Any], status: Any) -> None:
    insert(factory, org, row, status="smoke_failed", failure_code="adapter_not_applied",
           max_logit_delta=None, answer_sha256=None, base_answer_sha256=None,
           answer_token_ids=None)  # fmt: skip
    got = status()
    check(
        f"N a later failure decides over an older pass: latest_reload_failed ({got})",
        (got.get("status"), got.get("code")) == ("REFUSED", "latest_reload_failed"),
    )
    insert(factory, org, row)
    got = status()
    check(
        f"N a later pass restores SMOKE_PASSED ({got.get('status')})",
        got.get("status") == "SMOKE_PASSED",
    )
    insert(factory, org, row, serving_profile="vllm-0.34.0:simulated", status="smoke_failed",
           failure_code="tool_call_in_text", max_logit_delta=None, answer_sha256=None,
           base_answer_sha256=None, answer_token_ids=None)  # fmt: skip
    got = status()
    check(
        f"N a newer record of another profile is not read in place of this one ({got.get('status')})",
        got.get("status") == "SMOKE_PASSED",
    )
    insert(factory, org, row, simulated=True)
    got = status()
    check(
        f"N a later simulated pass never qualifies: reload_record_simulated ({got})",
        (got.get("status"), got.get("code")) == ("REFUSED", "reload_record_simulated"),
    )


def tenants(
    owner: Any,
    factory: Any,
    org: uuid.UUID,
    row: dict[str, Any],
    env: dict[str, str],
    ids: list[str],
) -> None:
    other = p2r.local_scene(owner, p2r.LAST_BASE[0], "bases/other", "sha256:" + "3" * 64)[0]
    with tenant_scoped_session_for(factory, TenantContext(organization_id=other)) as session:
        seen = session.execute(text("SELECT count(*) FROM adapter_reload_records")).scalar()
    check(f"T another organization sees none of the records ({seen})", seen == 0)
    got = refused(lambda: insert(factory, other, row))
    check(
        f"T another organization cannot write a record into this organization ({got[:90]})",
        "row-level security" in got or "adapter_reload_record_binding_mismatch" in got,
    )
    code, out = run_cli(
        ["training-job", "reload-status", "--organization-id", str(other), *ids[2:]], env
    )
    check(
        f"T another organization reads not_a_factory_adapter for the version ({out})",
        (out.get("status"), out.get("code")) == ("REFUSED", "not_a_factory_adapter"),
    )


def downgrade(migration_url: str) -> None:
    done = reg._alembic(["downgrade", "-1"], migration_url)
    check(
        f"D the downgrade refuses while records exist ({done.returncode})",
        done.returncode != 0 and "adapter_reload_records_present" in done.stderr,
    )


if __name__ == "__main__":
    main()
