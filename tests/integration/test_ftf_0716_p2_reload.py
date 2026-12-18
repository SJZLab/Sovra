#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0716-P2 -- the final adapter reloaded for actual inference, on real services and a real
adapter: the pinned Axolotl trains a LoRA adapter on CPU under the real supervisor (FTF-R003),
FTF-0715 packages it, stores it in the real SeaweedFS S3 API (SSE-C) and registers it on real
PostgreSQL 16 as the restricted `sovra_app` role under row-level security, against the project's
local base version; FTF-0716-P1 materialises it under a serving root; then:

  - R1 `training-job reload-probe` through the worker's entry point (`workers.training.__main__`):
    RELOADED, CPU PEFT, not simulated, the adapter changing the model, bound to the adapter's and
    the base's registered digests, the serving probe's prompt and decoding; exit 0;
  - R2 one content-free `adapter_reload.probe` audit event by the training worker in the tenant,
    with the same bindings and answer hash (no answer text);
  - R3 again, through `probe_reload_version`: the same answer, token for token;
  - T1 another organization's worker cannot probe this organization's version (row-level
    security: not_a_factory_adapter, the child never runs);
  - T2 the app role re-digests the base artifact row (it may UPDATE that row): refused, bound to
    the base version's digest; restored;
  - T3 a base file changed on disk: refused; restored;
  - T4 the base's copy removed from the serving root: refused, nothing loaded.

Requires SOVRA_DATABASE_URL (migration owner), SOVRA_APP_DB_PASSWORD and Docker (SeaweedFS).
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0716_p2_reload.py
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import secrets
import shutil
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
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


reg: Any = _load("ftf_0715_p2_registration", HERE / "test_ftf_0715_p2_registration.py")
rr: Any = _load("ftf_r003_p3_real_run", HERE / "test_ftf_r003_p3_real_run.py")
s3lab: Any = _load("ftf_0501_direct_upload_s3", HERE / "test_ftf_0501_direct_upload_s3.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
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

CID = "FTF-0716-P2"
FAILURES: list[str] = []
CHECKS = [0]
LICENSE_ID = "apache-2.0"
ACTOR = ActorInfo(actor_type="worker", actor_id="training-worker", request_id="req-0716-p2")


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def refusal(action: Any) -> object:
    try:
        action()
    except arp.ReloadProbeError as exc:
        return (exc.code, exc.reason)
    return "no refusal"


def local_scene(owner: Any, base: Any, location: str, digest: str) -> tuple[uuid.UUID, ...]:
    """An organization's project whose base is a ready, licensed LOCAL artifact (the verified
    base's copy at `location` under the serving root, `digest` its FTF-0304 digest) and the
    full-weight version of it the adapter is registered against."""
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
            origin="imported_weights",
            trainable_artifact_id=artifact.id,
            weights_digest=digest,
            base_model_revision=base.base_revision,
            adapter_only=False,
            lineage_completeness="partial",
            created_by="seed",
        )
        session.add(version)
        session.flush()
        made = (org.id, project.id, artifact.id, version.id)
        session.commit()
    return made


def main() -> None:
    migration_url = reg._required_env("SOVRA_DATABASE_URL")
    reg._required_env("SOVRA_APP_DB_PASSWORD")
    done = reg._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head runs cleanly\n{done.stderr[-600:]}", done.returncode == 0)
    world = real_world()
    try:
        _proof(world)
    finally:
        shutil.rmtree(world.root, ignore_errors=True)
    if FAILURES:
        print(f"{CID} reload real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} reload real proof: all {CHECKS[0]} checks passed")


# the base of the last world built (FTF-0716-P4's proof seeds another organization with it)
LAST_BASE: list[Any] = []


def real_world() -> SimpleNamespace:
    """The world of this proof, also FTF-0716-P4's: a real CPU training by the pinned Axolotl,
    packaged into the real SeaweedFS S3 API (SSE-C) and registered on PostgreSQL as `sovra_app`
    against the project's local base version, materialised under a fresh serving root. Needs
    SOVRA_DATABASE_URL and SOVRA_APP_DB_PASSWORD; the caller removes `root`."""
    migration_url = reg._required_env("SOVRA_DATABASE_URL")
    app_password = reg._required_env("SOVRA_APP_DB_PASSWORD")
    # the real CPU training first (no service is needed for it)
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
    root = Path(tempfile.mkdtemp(prefix="ftf0716p2-root-"))
    base = prepared.base
    LAST_BASE[:] = [base]
    location = f"bases/{uuid.uuid4().hex[:12]}"
    shutil.copytree(base.directory, root / location)
    digest = f"sha256:{resolve_local_artifact(root, location).manifest_sha256}"
    owner = create_engine(migration_url)
    app_url = reg._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url), expire_on_commit=False)
    org, project, base_artifact, base_version = local_scene(owner, base, location, digest)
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
    check(
        "R0 the trained adapter is registered against the local base version",
        registered.parent_model_version_id == base_version,
    )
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
    return SimpleNamespace(
        root=root, base=base, location=location, base_digest=digest, owner=owner,
        app_url=app_url, factory=factory, org=org, project=project, base_artifact=base_artifact,
        base_version=base_version, registered=registered, version=version,
        materialised=materialised, adapter_digest=registered.weights_digest,
    )  # fmt: skip


def _proof(world: SimpleNamespace) -> None:
    root, base, location, digest = world.root, world.base, world.location, world.base_digest
    owner, app_url, factory = world.owner, world.app_url, world.factory
    org, project, base_artifact = world.org, world.project, world.base_artifact
    base_version, registered, version = world.base_version, world.registered, world.version
    materialised = world.materialised
    env = {"SOVRA_DATABASE_URL": app_url, "SOVRA_SERVING_APPROVED_ROOTS": str(root)}
    argv = [
        "training-job",
        "reload-probe",
        "--organization-id",
        str(org),
        "--project-id",
        str(project),
        "--model-version-id",
        str(version),
    ]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv, env=env)
    result = json.loads(out.getvalue().strip().splitlines()[-1])
    check(
        f"R1 training-job reload-probe: RELOADED on CPU PEFT, not simulated, exit 0 ({code}, "
        f"{result})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "RELOADED"
        and result.get("serving_profile") == "cpu-peft"
        and result.get("simulated") is False,
    )
    check(
        "R1 the trained adapter changes the model",
        type(result.get("max_logit_delta")) is float and result["max_logit_delta"] > 0.0,
    )
    check(
        "R1 bound to the adapter's and the base's registered digests and to the serving probe",
        result.get("adapter_weights_digest") == registered.weights_digest
        == materialised.weights_digest
        and result.get("base_model_version_id") == str(base_version)
        and result.get("base_weights_digest") == digest
        and result.get("probe_prompt_sha256") == arp.PROBE_PROMPT_SHA256
        and result.get("decoding_sha256") == arp.DECODING_SHA256,
    )  # fmt: skip
    with owner.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT actor_type, actor_id, organization_id, details_json FROM audit_events "
                "WHERE action = 'adapter_reload.probe' AND resource_id = :v"
            ),
            {"v": str(version)},
        ).all()
    details = rows[0].details_json if len(rows) == 1 else {}
    check(
        f"R2 one content-free probe audit event by the training worker in the tenant ({rows})",
        len(rows) == 1
        and (rows[0].actor_type, rows[0].actor_id, rows[0].organization_id)
        == ("worker", "training-worker", org)
        and details.get("answer_sha256") == result.get("answer_sha256")
        and details.get("serving_profile") == "cpu-peft"
        and details.get("simulated") is False
        and "answer" not in details
        and "answer_text" not in details,
    )

    def probe(**over: Any) -> arp.ReloadProbe:
        kwargs: dict[str, Any] = {
            "organization_id": org,
            "project_id": project,
            "model_version_id": version,
            "serving_roots": (root,),
            "actor": ACTOR,
            "interpreter": sys.executable,
        }
        kwargs.update(over)
        return arp.probe_reload_version(factory, **kwargs)

    again = probe()
    check(
        f"R3 the same copies answer the same, token for token ({again.answer_token_ids})",
        again.answer_sha256 == result.get("answer_sha256")
        and 0 < len(again.answer_token_ids) <= 16
        and again.base_answer_sha256 == result.get("base_answer_sha256"),
    )
    other_org, _p, _a, _v = local_scene(owner, base, location, digest)
    ran: list[Any] = []
    check(
        "T1 another organization cannot probe this version (row-level security), nothing runs",
        refusal(lambda: probe(organization_id=other_org, run=lambda **k: ran.append(k)))
        == ("not_a_factory_adapter", "no_factory_adapter_package_version")
        and ran == [],
    )
    _tampered_base(factory, org, base_artifact, digest, root, location, probe)


def _tampered_base(
    factory: Any,
    org: uuid.UUID,
    base_artifact: uuid.UUID,
    digest: str,
    root: Path,
    location: str,
    probe: Any,
) -> None:
    from app.db.tenant_context import TenantContext, tenant_scoped_session_for

    def set_base_digest(value: str) -> None:
        with tenant_scoped_session_for(factory, TenantContext(organization_id=org)) as session:
            session.execute(
                text("UPDATE trainable_artifacts SET weights_digest = :d WHERE id = :i"),
                {"d": value, "i": base_artifact},
            )

    set_base_digest("sha256:" + "b" * 64)
    try:
        check(
            "T2 a base artifact row re-digested by the app role is refused",
            refusal(probe) == ("base_not_servable", "base_artifact_row_differs_from_the_version"),
        )
    finally:
        set_base_digest(digest)
    config = root / location / "config.json"
    kept = config.read_bytes()
    config.write_bytes(kept + b" ")
    try:
        check(
            "T3 a base file changed on disk is refused",
            refusal(probe) == ("base_not_servable", "base_copy_not_verified_under_one_root"),
        )
    finally:
        config.write_bytes(kept)
    moved = root.parent / f"{root.name}-base"
    shutil.move(root / location, moved)
    try:
        check(
            "T4 no base copy under the serving root is refused",
            refusal(probe) == ("base_not_servable", "base_copy_not_verified_under_one_root"),
        )
    finally:
        shutil.move(moved, root / location)
    check("T5 restored, the probe passes again", probe().max_logit_delta > 0.0)


if __name__ == "__main__":
    main()
