#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0715-P3 -- the final adapter package on the training job's own path.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0715_p3.py` (needs the `axolotl` extra: jobs
are compiled FTF-R003 fixture jobs published by the real supervisor with a stand-in trainer;
tests/integration/test_ftf_0715_p3_real_run.py runs a real CPU training through prepare and run
into real SeaweedFS and PostgreSQL).

- S: the special tokens the trainer's `tokenizer_config.json` names (`bos_token` ... `mask_token`,
  `additional_special_tokens`) must be base tokens (`tokenizer_differs_from_base`).
- F: the base facts `prepare` records (`ftf.base_facts.v1`): built from the verified base and the
  license acceptance, read back only whole (`base_unresolved`).
- R: `training-job prepare` records them in the compiled job's manifest, under the inputs digest
  `run` verifies: the verified base's own facts and the artifact row's license and acceptance; an
  edited record is `inputs_tampered`; the compile refuses facts of another base.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import dataclasses
import functools
import hashlib
import importlib.util
import json
import os
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_0715_p2_task", ROOT / "tests" / "tasks" / "test_ftf_0715_p2.py"
)
assert _spec is not None and _spec.loader is not None
p2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_0715_p2_task"] = p2
_spec.loader.exec_module(p2)  # helpers only; its suites do not run
p1: Any = p2.p1

sys.path.insert(0, str(ROOT / "tests" / "tasks"))
import ftf_r003_live as live  # noqa: E402
from packages.litellm_client.alias_reconciliation import AliasReconciliationResult  # noqa: E402

# Imported by name so the mutation gate runs this file against mutants of the modules it proves.
from workers.training import __main__ as cli  # noqa: E402
from workers.training import adapter_package_registration as apr  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import final_adapter_packaging as fp  # noqa: E402
from workers.training import job_packaging as jp  # noqa: E402
from workers.training import training_job as tj  # noqa: E402
from workers.training import training_job_prepare as tp  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.training_job_preparation import prepare_training_job  # noqa: E402

import app.training.training_experiment_store as tes  # noqa: E402
from app.artifacts import adapter_package_identity as api  # noqa: E402
from app.artifacts import training_capability_classifier as tcc  # noqa: E402
from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402
from app.model_versions.model_version_schema import ModelVersion  # noqa: E402

CID = "FTF-0715-P3"
FAILURES: list[str] = []
ACCEPTED_BY = "b2222222-2222-4222-8222-222222222222"
ACCEPTED_AT = "2026-12-09T12:00:00+00:00"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def expect(label: str, action: Callable[[], object], code: str, reason: str) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = (getattr(exc, "code", type(exc).__name__), getattr(exc, "reason", None))
        check(f"{label}: {code}/{reason} (got {got})", got == (code, reason))
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


def _build(job: Path, compiled: Any) -> fp.AdapterPackage:
    return fp.build_adapter_package(
        job,
        job / "output",
        p1.base_refs(job),
        training_config_sha256=compiled.training_config_sha256,
    )


def special_token_suite() -> None:
    """S: every special token the trainer's config names is a base token."""
    _c, probe = p1.published_job()
    base = json.loads((probe / "base" / "tokenizer.json").read_text())
    known = base["added_tokens"][0]["content"]
    lacks = "trainer_tokenizer_names_a_token_the_base_lacks"
    unreadable = "tokenizer_vocabulary_unreadable"
    absent = "<not-in-base>"
    cases: list[tuple[str, dict[str, Any], str]] = [
        (f"names {field} the base lacks", {field: absent}, lacks)
        for field in fp.SPECIAL_TOKEN_FIELDS
    ]
    cases += [
        (
            "names pad_token the base lacks as an AddedToken",
            {"pad_token": {"content": absent}},
            lacks,
        ),
        (
            "lists an additional special token the base lacks",
            {"additional_special_tokens": [known, absent]},
            lacks,
        ),
        (
            "lists an additional special token the base lacks as an AddedToken",
            {"additional_special_tokens": [{"content": absent}]},
            lacks,
        ),
        ("names a number for pad_token", {"pad_token": 7}, unreadable),
        ("names an AddedToken with no content", {"pad_token": {"special": True}}, unreadable),
        (
            "names an AddedToken whose content is a number",
            {"pad_token": {"content": 7}},
            unreadable,
        ),
        (
            "lists additional special tokens as one text",
            {"additional_special_tokens": known},
            unreadable,
        ),
        (
            "lists a number as an additional special token",
            {"additional_special_tokens": [7]},
            unreadable,
        ),
    ]
    for label, config, reason in cases:
        compiled, job = p1.published_job(config=json.dumps(config).encode())
        expect(
            f"S1 a trainer tokenizer_config.json that {label}",
            functools.partial(_build, job, compiled),
            "tokenizer_differs_from_base",
            reason,
        )
    accepted: list[tuple[str, dict[str, Any]]] = [
        ("names every special token as a base token", {f: known for f in fp.SPECIAL_TOKEN_FIELDS}),
        ("names pad_token as an AddedToken of a base token", {"pad_token": {"content": known}}),
        (
            "lists base tokens as additional special tokens",
            {"additional_special_tokens": [known, {"content": known}]},
        ),
        (
            "names nothing (every field null)",
            {**dict.fromkeys(fp.SPECIAL_TOKEN_FIELDS), "additional_special_tokens": None},
        ),
    ]
    for label, config in accepted:
        compiled, job = p1.published_job(config=json.dumps(config).encode())
        try:
            outcome: object = _build(job, compiled).document["trainer_saved_tokenizer"][
                "token_ids_identical_to_base"
            ]
        except fp.PackagingError as exc:
            outcome = f"refused {exc.code}/{exc.reason}"
        check(
            f"S2 a trainer tokenizer_config.json that {label} is accepted (got {outcome})",
            outcome is True,
        )


def _refs() -> fp.BaseRefs:
    return fp.BaseRefs(
        trainable_artifact_id="a1111111-1111-4111-8111-111111111111",
        base_model_revision="v1-04ef3da6",
        weights_digest="sha256:" + "a" * 64,
        base_manifest_sha256="b" * 64,
        tokenizer_revision="v1-04ef3da6",
        chat_template_sha256="c" * 64,
        license_id="apache-2.0",
        tokenizer_files=(("tokenizer.json", "d" * 64), ("tokenizer_config.json", "e" * 64)),
    )


def _drop(facts: dict[str, Any], *, key: str) -> None:
    facts.pop(key)


def _merge(facts: dict[str, Any], *, values: dict[str, Any]) -> None:
    facts.update(values)


def facts_suite() -> None:
    """F: the recorded base facts, built and read back only whole."""
    refs = _refs()
    facts = fp.base_facts(refs, license_accepted_by=ACCEPTED_BY, license_accepted_at=ACCEPTED_AT)
    check(
        "F1 the record holds every base reference, the tokenizer digests and the acceptance",
        facts
        == {
            "schema": "ftf.base_facts.v1",
            "trainable_artifact_id": refs.trainable_artifact_id,
            "base_model_revision": refs.base_model_revision,
            "weights_digest": refs.weights_digest,
            "base_manifest_sha256": refs.base_manifest_sha256,
            "tokenizer_revision": refs.tokenizer_revision,
            "chat_template_sha256": refs.chat_template_sha256,
            "license_id": refs.license_id,
            "tokenizer_files": [list(row) for row in refs.tokenizer_files],
            "license_acceptance": {"accepted_by": ACCEPTED_BY, "accepted_at": ACCEPTED_AT},
        },
    )
    check(
        "F2 read back through JSON it is the same BaseRefs",
        fp.base_refs_from_facts(json.loads(json.dumps(facts))) == refs,
    )
    expect(
        "F3 no record",
        lambda: fp.base_refs_from_facts(None),
        "base_unresolved",
        "base_facts_missing",
    )

    def edited(change: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
        copied = copy.deepcopy(facts)
        change(copied)
        return copied

    incomplete: list[tuple[str, object]] = [
        ("a list", [facts]),
        ("another schema", edited(lambda f: f.update(schema="ftf.base_facts.v2"))),
        ("tokenizer files as a tuple-like text", edited(lambda f: f.update(tokenizer_files="x"))),
        ("a tokenizer row of three", edited(lambda f: f["tokenizer_files"][0].append(1))),
        (
            "a tokenizer row that is text",
            edited(lambda f: f["tokenizer_files"].__setitem__(0, "ab")),
        ),
        ("an extra key", edited(lambda f: f.update(extra=1))),
    ]
    incomplete += [
        (f"no {key}", edited(functools.partial(_drop, key=key))) for key in sorted(facts)
    ]
    for label, value in incomplete:
        expect(
            f"F4 a record with {label}",
            functools.partial(fp.base_refs_from_facts, value),
            "base_unresolved",
            "base_facts_incomplete",
        )
    for label, acceptance in (
        ("a list", [ACCEPTED_BY, ACCEPTED_AT]),
        ("no accepting user", {"accepted_at": ACCEPTED_AT}),
        ("no time", {"accepted_by": ACCEPTED_BY}),
        ("an empty user", {"accepted_by": "", "accepted_at": ACCEPTED_AT}),
        ("an empty time", {"accepted_by": ACCEPTED_BY, "accepted_at": ""}),
        ("a numeric time", {"accepted_by": ACCEPTED_BY, "accepted_at": 1}),
        ("an extra key", {"accepted_by": ACCEPTED_BY, "accepted_at": ACCEPTED_AT, "x": "y"}),
    ):
        expect(
            f"F5 a license acceptance that is {label}",
            functools.partial(
                fp.base_refs_from_facts,
                edited(functools.partial(_merge, values={"license_acceptance": acceptance})),
            ),
            "base_unresolved",
            "base_license_acceptance_missing",
        )
    for label, change, reason in (
        (
            "an artifact id that is not a uuid",
            {"trainable_artifact_id": "x"},
            "base_artifact_id_invalid",
        ),
        (
            "an unpinned revision",
            {"base_model_revision": "main", "tokenizer_revision": "main"},
            "base_revision_not_pinned",
        ),
        (
            "another tokenizer revision",
            {"tokenizer_revision": "v2-04ef3da6"},
            "tokenizer_revision_differs_from_base",
        ),
        ("no license id", {"license_id": ""}, "license_id_missing"),
        (
            "a tokenizer file list out of order",
            {
                "tokenizer_files": [
                    ["tokenizer_config.json", "e" * 64],
                    ["tokenizer.json", "d" * 64],
                ]
            },
            "base_tokenizer_digests_invalid",
        ),
    ):
        expect(
            f"F6 a record with {label}",
            functools.partial(
                fp.base_refs_from_facts, edited(functools.partial(_merge, values=change))
            ),
            "base_unresolved",
            reason,
        )
    expect(
        "F7 base_facts refuses to record an unresolved base",
        lambda: fp.base_facts(
            fp.BaseRefs(**{**refs.__dict__, "base_model_revision": "main"}),
            license_accepted_by=ACCEPTED_BY,
            license_accepted_at=ACCEPTED_AT,
        ),
        "base_unresolved",
        "base_revision_not_pinned",
    )
    expect(
        "F8 base_facts refuses to record no acceptance",
        lambda: fp.base_facts(refs, license_accepted_by="", license_accepted_at=ACCEPTED_AT),
        "base_unresolved",
        "base_license_acceptance_missing",
    )


def record_suite() -> None:
    """R: prepare records the verified base's facts under the inputs digest."""
    case = p1.t2.fix.build()
    job, digest = live.prepare(case)
    manifest_path = job / "axolotl" / "compiled.json"
    manifest = json.loads(manifest_path.read_text())
    facts = manifest.get("base_facts")
    artifact = case.artifact
    tokenizer_files = [
        [name, hashlib.sha256((job / "base" / name).read_bytes()).hexdigest()]
        for name in fp.TOKENIZER_FILES
    ]
    check(
        f"R1 the compiled manifest records the base facts prepare verified ({facts})",
        facts
        == {
            "schema": fp.BASE_FACTS_SCHEMA,
            "trainable_artifact_id": str(artifact.id),
            "base_model_revision": artifact.base_model_revision,
            "weights_digest": artifact.weights_digest,
            "base_manifest_sha256": sv.base_manifest_sha256(job / "base"),
            "tokenizer_revision": case.config.doc["tokenizer"]["revision"],
            "chat_template_sha256": hashlib.sha256(
                json.loads((job / "base" / "tokenizer_config.json").read_text())[
                    "chat_template"
                ].encode()
            ).hexdigest(),
            "license_id": artifact.license_id,
            "tokenizer_files": tokenizer_files,
            "license_acceptance": {
                "accepted_by": str(artifact.license_accepted_by),
                "accepted_at": artifact.license_accepted_at.isoformat(),
            },
        },
    )
    loaded = cc.load_compiled_inputs(job, digest)
    check(
        "R2 the run reads them back with the job, the same base manifest the run requires",
        loaded.base_facts == facts
        and fp.base_refs_from_facts(loaded.base_facts).base_manifest_sha256
        == loaded.base_manifest_sha256,
    )
    original = manifest_path.read_bytes()
    for label, change in (
        ("another license", {"license_id": "mit"}),
        ("another revision", {"base_model_revision": "v9-04ef3da6"}),
        ("no acceptance", {"license_acceptance": None}),
    ):
        edited = {**manifest, "base_facts": {**facts, **change}}
        manifest_path.write_text(json.dumps(edited, sort_keys=True, separators=(",", ":")) + "\n")
        expect(
            f"R3 a compiled manifest whose base facts record {label}",
            functools.partial(cc.load_compiled_inputs, job, digest),
            "inputs_tampered",
            "manifest_differs_from_recorded_digest",
        )
        code, result = live.run_command(job, digest, store=live.Store())
        check(
            f"R4 `training-job run` on it is refused before anything runs ({code} {result})",
            result.get("status") == "BLOCKED" and result.get("code") == "inputs_tampered",
        )
    manifest_path.write_bytes(original)
    check("R5 restored, it loads again", cc.load_compiled_inputs(job, digest).base_facts == facts)
    from workers.training.training_job_preparation import prepare_training_job

    other = p1.t2.fix.build()
    prepared = prepare_training_job(
        other.config,
        other.artifact,
        connection=p1.t2.fix.fx.CONNECTION,
        workspace_root=other.root,
        mount_datasets=p1.t2.fix.mount,
        training_conversations=lambda _m: other.train,
        fetch=other.store.fetch,
    )
    expect(
        "R6 the compile refuses base facts that record another base's manifest",
        lambda: cc.compile_axolotl_inputs(
            other.config,
            job_directory=prepared.job_directory,
            base_directory=prepared.base.directory,
            renderer=prepared.chat_renderer,
            splits=other.splits(),
            base_facts={**facts, "base_manifest_sha256": "f" * 64},
        ),
        "base_facts_not_this_base",
        "base_facts_record_another_base_manifest",
    )
    check(
        "R7 ...and leaves no compiled directory",
        not (prepared.job_directory / "axolotl").exists(),
    )
    # The comparison is exact: a base manifest digest the compile computes is recorded only by
    # facts holding exactly it (stood in here as capitals, which no other digest equals).
    computed = cc._compiled_base_manifest
    cc_any: Any = cc
    cc_any._compiled_base_manifest = lambda _directory: "F" * 64
    try:
        compiled = cc.compile_axolotl_inputs(
            other.config,
            job_directory=prepared.job_directory,
            base_directory=prepared.base.directory,
            renderer=prepared.chat_renderer,
            splits=other.splits(),
            base_facts={**facts, "base_manifest_sha256": "F" * 64},
        )
        recorded: object = json.loads((compiled.directory / "compiled.json").read_text())[
            "base_facts"
        ]["base_manifest_sha256"]
    except cc.AxolotlConfigError as refused:
        recorded = refused.code
    finally:
        cc_any._compiled_base_manifest = computed
    check(
        f"R8 facts that record exactly the computed base manifest are recorded ({recorded})",
        recorded == "F" * 64,
    )


# -- P: prepare's own record of the base -----------------------------------------------------------


def _config(revision: str) -> Any:
    return SimpleNamespace(doc={"tokenizer": {"revision": revision}})


def prepare_facts_suite() -> None:
    """P: `training_job_prepare._base_facts` records exactly the base's two tokenizer files, and a
    base it cannot record whole stops the prepare FAILED with the typed refusal."""
    directory = p1.scratch("base")
    (directory / "config.json").write_text("{}")
    tokenizer_sha, config_sha = "d" * 64, "e" * 64

    def base(revision: str) -> Any:
        return SimpleNamespace(
            artifact_id=str(uuid.uuid4()),
            base_revision=revision,
            weights_digest=p2.BASE_DIGEST,
            directory=directory,
            tokenizer_config=SimpleNamespace(chat_template_sha256="c" * 64),
            files=(
                SimpleNamespace(path="tokenizer_config.json", sha256=config_sha),
                SimpleNamespace(path="vocab.json", sha256="1" * 64),
                SimpleNamespace(path=" Tokenizer.JSON", sha256="2" * 64),
                SimpleNamespace(path="tokenizer.json", sha256=tokenizer_sha),
            ),
        )

    artifact = SimpleNamespace(
        license_id="apache-2.0",
        license_accepted_by=ACCEPTED_BY,
        license_accepted_at=datetime(2026, 12, 9, 12, tzinfo=UTC),
    )
    try:
        facts: object = tp._base_facts(
            _config(p2.REVISION),
            artifact,
            base(p2.REVISION),
        )
    except tp._Stop as stopped:
        facts = (stopped.outcome.code, stopped.outcome.reason)
    check(
        f"P1 prepare records the base's own two tokenizer files, nothing that only resembles one "
        f"({facts})",
        isinstance(facts, dict)
        and facts["tokenizer_files"]
        == [["tokenizer.json", tokenizer_sha], ["tokenizer_config.json", config_sha]]
        and facts["license_acceptance"]
        == {"accepted_by": ACCEPTED_BY, "accepted_at": "2026-12-09T12:00:00+00:00"},
    )
    try:
        tp._base_facts(_config("main"), artifact, base("main"))
        stopped_with: object = None
    except tp._Stop as stopped:
        stopped_with = (stopped.outcome.status, stopped.outcome.code, stopped.outcome.reason)
    check(
        f"P2 a base it cannot record whole stops the prepare, typed ({stopped_with})",
        stopped_with == ("FAILED", "base_unresolved", "base_revision_not_pinned"),
    )


# -- W: the run path, with the real packager on the P2 stand-ins ----------------------------------


ORG, PROJECT = uuid.UUID(live.ORG), uuid.UUID(live.PROJECT)


def _scene(world: Any, *, revision: str = p2.REVISION) -> uuid.UUID:
    """The organization's ready, licensed base artifact row and its one version (the parent)."""
    base_id = uuid.uuid4()
    now = datetime.now(UTC)
    with world.factory() as session:
        session.execute(text("INSERT INTO projects (id) VALUES (:i)"), {"i": PROJECT.hex})
        session.add(
            TrainableArtifact(
                id=base_id,
                organization_id=ORG,
                display_name=f"base-{base_id}",
                source_type="huggingface",
                source_uri="acme-org/real-base-model",
                model_family="llama",
                base_model_revision=revision,
                weights_digest=p2.BASE_DIGEST,
                license_id="apache-2.0",
                license_accepted_by=ACCEPTED_BY,
                license_accepted_at=now,
                trust_remote_code_allowed=False,
                required_python_packages_json=[],
                minimum_gpu_profile_json={},
                status="ready",
            )
        )
        session.add(
            ModelVersion(
                id=uuid.uuid4(),
                organization_id=ORG,
                project_id=PROJECT,
                version_number=1,
                import_kind="full_weight",
                origin="imported_weights",
                trainable_artifact_id=base_id,
                weights_digest=p2.BASE_DIGEST,
                base_model_revision=revision,
                adapter_only=False,
                lineage_completeness="partial",
                created_by="seed",
            )
        )
        session.commit()
    return base_id


@dataclasses.dataclass
class Job:
    directory: Path
    digest: str
    interpreter: str
    record: Path


def _job(base_id: uuid.UUID, *, facts: bool = True, tokenizer: bool = True) -> Job:
    """A compiled fixture job whose manifest records base facts for `base_id` (unless `facts` is
    false: a compile that recorded none), and the stand-in trainer that publishes it."""
    case = p1.t2.fix.build()
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=p1.t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=p1.t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    job = prepared.job_directory
    recorded = None
    if facts:
        recorded = fp.base_facts(
            fp.BaseRefs(
                trainable_artifact_id=str(base_id),
                base_model_revision=p2.REVISION,
                weights_digest=p2.BASE_DIGEST,
                base_manifest_sha256=sv.base_manifest_sha256(job / "base"),
                tokenizer_revision=p2.REVISION,
                chat_template_sha256=hashlib.sha256(p1.TEMPLATE).hexdigest(),
                license_id="apache-2.0",
                tokenizer_files=tuple(
                    (name, hashlib.sha256((job / "base" / name).read_bytes()).hexdigest())
                    for name in fp.TOKENIZER_FILES
                ),
            ),
            license_accepted_by=ACCEPTED_BY,
            license_accepted_at=ACCEPTED_AT,
        )
    compiled = cc.compile_axolotl_inputs(
        case.config,
        job_directory=job,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits(),
        base_facts=recorded,
        # FTF-H014-P2: the fingerprint's revision is the base facts' own when they are recorded.
        tokenizer_revision=(recorded or {}).get("tokenizer_revision")
        or case.config.doc["tokenizer"]["revision"],
    )
    source = p1.t2.synthetic_output(p1.scratch("syn") / "output")
    if tokenizer:
        for name, content in p1.TRAINER_FILES.items():
            (source / name).write_bytes(content)
        saved = p1.trainer_tokenizer(json.loads((job / "base" / "tokenizer.json").read_text()))
        (source / "tokenizer.json").write_text(json.dumps(saved, indent=1))
    record = p1.scratch("rec")
    return Job(
        job, cc.inputs_sha256(compiled), p1.t3.trainer(source, job / "output", record), record
    )


def _launches(job: Job) -> int:
    launches = job.record / "launches"
    return len(launches.read_text().splitlines()) if launches.is_file() else 0


class World:
    """The P2 registry stand-in (SQLite; the tenant session stood in) and the in-memory S3."""

    def __init__(self) -> None:
        self.db = p2.World()
        self.s3 = p2.FakeS3()

    def packager(self, request_id: str = "req-0715-p3") -> jp.StoragePackager:
        return jp.StoragePackager(p2.storage(), self.db.factory, request_id, client=self.s3)

    def rows(self) -> tuple[int, int]:
        return self.db.count(TrainableArtifact, ORG), self.db.count(ModelVersion, ORG)

    def audits(self, action: str) -> list[Any]:
        return self.db.audits(ORG, action)

    def puts(self) -> int:
        """How many objects the store holds (an attempted write that failed stored nothing)."""
        return len(self.s3.objects)


@contextlib.contextmanager
def _registry(world: World) -> Any:
    saved = (apr.tenant_scoped_session_for, apr._next_version_number)
    apr_any: Any = apr
    apr_any.tenant_scoped_session_for = world.db.tenant_session
    apr_any._next_version_number = world.db.next_version
    try:
        yield
    finally:
        apr_any.tenant_scoped_session_for, apr_any._next_version_number = saved


def _run(job: Job, packager: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    kwargs.setdefault("store", live.Store())
    return live.run_command(
        job.directory, job.digest, interpreter=job.interpreter, packager=packager, **kwargs
    )


def run_path_suite() -> None:
    """W: `training-job run` packages, stores and registers the candidate version."""
    world = World()
    with _registry(world):
        _run_path_cases(world)


def _run_path_cases(world: World) -> None:
    base_id = _scene(world.db)
    job = _job(base_id)
    store = live.Store()
    code, result = _run(job, world.packager(), store=store)
    version = result.get("version") or {}
    check(
        f"W1 run: COMPLETED, exit 0, with the registered candidate version ({code} {result})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and version.get("created") is True
        and version.get("version_number") == 2
        and version.get("manifest_uri", "").startswith(f"s3://{p2.BUCKET}/"),
    )
    with world.db.factory() as session:
        row = session.get(
            ModelVersion, uuid.UUID(version.get("model_version_id", str(uuid.uuid4())))
        )
        artifact = session.get(
            TrainableArtifact, uuid.UUID(version.get("trainable_artifact_id", str(uuid.uuid4())))
        )
    check(
        "W2 the version row is the factory-trained adapter, created by the training worker, "
        "its parent the version the run reports",
        row is not None
        and str(row.parent_model_version_id) == version.get("parent_model_version_id")
        and row.origin == "factory_trained"
        and row.adapter_only is True
        and row.created_by == jp.WORKER_ACTOR_ID
        and row.weights_digest == version.get("weights_digest"),
    )
    check(
        "W3 its artifact row names the stored manifest, the license inherited from the base",
        artifact is not None
        and artifact.source_uri == version.get("manifest_uri")
        and artifact.license_id == "apache-2.0",
    )
    events = world.audits(apr.AUDIT_REGISTERED)
    check(
        f"W4 one register audit event, by the worker, never the submitter ({len(events)})",
        len(events) == 1
        and (events[0].actor_type, events[0].actor_id) == ("worker", jp.WORKER_ACTOR_ID)
        and events[0].request_id == "req-0715-p3",
    )
    states = [b.last_state for b in store.beats]
    check(
        f"W5 one `finishing` beat after the run, before the package ({states})",
        states[0] == "starting" and states[-1] == "finishing" and states.count("finishing") == 1,
    )
    stored = json.loads(
        apr.read_package_manifest(
            p2.storage(), version.get("manifest_uri", ""), organization_id=ORG, client=world.s3
        )
    )
    facts = cc.load_compiled_inputs(job.directory, job.digest).base_facts
    check(
        "W6 the stored manifest's base is the base facts prepare recorded",
        facts is not None
        and stored["base"]["trainable_artifact_id"] == facts["trainable_artifact_id"]
        and stored["base"]["base_model_revision"] == facts["base_model_revision"]
        and stored["tokenizer"]["revision"] == facts["tokenizer_revision"]
        and stored["chat_template"]["sha256"] == facts["chat_template_sha256"]
        and stored["license"]["license_id"] == facts["license_id"]
        and [row[::2] for row in stored["tokenizer"]["files"]] == facts["tokenizer_files"],
    )
    rows, puts = world.rows(), world.puts()
    attempted = sum(1 for call in world.s3.calls if call[0] == "PUT")
    code, again = _run(job, world.packager())
    check(
        f"W7 run again: ALREADY_PUBLISHED with the same version, nothing new ({code} {again})",
        code == cli.EXIT_SUPPORTED
        and again.get("status") == "ALREADY_PUBLISHED"
        and (again.get("version") or {}).get("model_version_id") == version.get("model_version_id")
        and (again.get("version") or {}).get("created") is False
        and world.rows() == rows
        and world.puts() == puts
        and sum(1 for call in world.s3.calls if call[0] == "PUT") == attempted
        and len(world.audits(apr.AUDIT_REGISTERED)) == 1
        and _launches(job) == 1,
    )
    _refusal_cases(world, base_id)


def _refused(
    world: World,
    label: str,
    job: Job,
    reason: str,
    *,
    launched: int,
    failure_reason: str | None = None,
    **kwargs: Any,
) -> None:
    rows, puts = world.rows(), world.puts()
    failed = len(world.audits(apr.AUDIT_FAILED))
    code, result = _run(job, kwargs.pop("packager", None) or world.packager(), **kwargs)
    check(
        f"{label}: FAILED artifact_validation_failed/{reason}, exit 3 ({code} {result})",
        code == cli.EXIT_BLOCKED
        and (result.get("status"), result.get("code"), result.get("reason"))
        == ("FAILED", "artifact_validation_failed", reason)
        and "version" not in result,
    )
    check(f"{label}: no row and nothing stored", world.rows() == rows and world.puts() == puts)
    events = world.audits(apr.AUDIT_FAILED)
    check(
        f"{label}: one adapter_package.failed audit event by the worker with the code",
        len(events) == failed + 1
        and events[-1].actor_id == jp.WORKER_ACTOR_ID
        and events[-1].details_json.get("failure_code") == reason
        and (
            failure_reason is None
            or events[-1].details_json.get("failure_reason") == failure_reason
        ),
    )
    check(f"{label}: launched {launched} trainer(s) ({_launches(job)})", _launches(job) == launched)
    metrics = result.get("metrics")
    check(
        f"{label}: the metrics a finished run wrote are still reported, none for a run that never "
        f"started (FTF-0711-P1: {metrics})",
        (metrics or {}).get("status") == "RECORDED" if launched else metrics is None,
    )


def _refusal_cases(world: World, base_id: uuid.UUID) -> None:
    _refused(
        world,
        "W8 a job compiled without base facts",
        _job(base_id, facts=False),
        "base_unresolved",
        launched=0,
        failure_reason="base_facts_missing",
    )
    _refused(
        world,
        "W9 a published adapter with no tokenizer files",
        _job(base_id, tokenizer=False),
        "artifact_file_missing",
        launched=1,
    )
    other = World()
    with _registry(other):
        other_base = _scene(other.db, revision="v2-04ef3da6")
        _refused(
            other,
            "W10 a base whose stored revision is not the one recorded",
            _job(other_base),
            "base_unresolved",
            launched=1,
        )
    failing = World()
    failing.s3 = p2.FakeS3()
    failing.s3.fail = "put"
    with _registry(failing):
        failing_base = _scene(failing.db)
        _refused(
            failing,
            "W11 a store that refuses the upload",
            _job(failing_base),
            "package_storage_unavailable",
            launched=1,
        )
    job = _job(base_id)
    rows = world.rows()
    lost = live.Store(fail_after=1)
    code, result = _run(job, world.packager(), store=lost)
    check(
        f"W12 the lease lost before the package: FAILED lease_lost, nothing registered ({result})",
        code == cli.EXIT_BLOCKED
        and (result.get("status"), result.get("code"), result.get("reason"))
        == ("FAILED", "lease_lost", "lease_unconfirmed_before_packaging")
        and (result.get("metrics") or {}).get("status") == "RECORDED"
        and world.rows() == rows,
    )
    _outage_cases(world, base_id)
    job = _job(base_id)
    for reason in ("package_key_missing", "database_not_configured"):
        store = live.Store()
        code, result = _run(job, tj.PackagerUnconfigured(reason), store=store)
        check(
            f"W13 no package storage ({reason}): BLOCKED before anything, no beat ({result})",
            code == cli.EXIT_BLOCKED
            and (result.get("status"), result.get("code"), result.get("reason"))
            == ("BLOCKED", "adapter_package_storage_unconfigured", reason)
            and store.beats == []
            and _launches(job) == 0,
        )


class _FailingFactory:
    """A session factory whose first `failures` sessions raise as an unreachable database does
    (`OperationalError`); then the real one (or always, with `failures=None`)."""

    def __init__(self, real: Any, failures: int | None) -> None:
        self.real, self.failures = real, failures

    def __call__(self) -> Any:
        if self.failures is None or self.failures > 0:
            if self.failures is not None:
                self.failures -= 1
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        return self.real()


def _outage_cases(world: World, base_id: uuid.UUID) -> None:
    """The registry's database failing under the package: typed, never a crash."""
    for label, failures, facts, audited in (
        ("down for the whole package", None, True, False),
        ("down for the registration, back for the audit", 1, True, True),
        ("down while refusing missing base facts", None, False, False),
    ):
        job = _job(base_id, facts=facts)
        packager = jp.StoragePackager(
            p2.storage(), _FailingFactory(world.db.factory, failures), "req-0715-p3", world.s3
        )
        rows, failed = world.rows(), len(world.audits(apr.AUDIT_FAILED))
        code, result = _run(job, packager)
        check(
            f"W14 the registry database {label}: FAILED artifact_validation_failed/"
            f"registry_unavailable, exit 3 ({code} {result})",
            code == cli.EXIT_BLOCKED
            and (result.get("status"), result.get("code"), result.get("reason"))
            == ("FAILED", "artifact_validation_failed", "registry_unavailable")
            and world.rows() == rows,
        )
        events = world.audits(apr.AUDIT_FAILED)
        check(
            f"W14 ...{label}: the failure audited only where the database took it",
            len(events) == failed + (1 if audited else 0)
            and (
                not audited or events[-1].details_json.get("failure_code") == "registry_unavailable"
            ),
        )


# -- A: an adapter package is never a trainable base ----------------------------------------------


def _artifact(source_uri: str, *, source_type: str = "private_s3") -> TrainableArtifact:
    """A row as FTF-0715-P2 registers one for a package (or, with another URI, a real base)."""
    return TrainableArtifact(
        id=uuid.uuid4(),
        organization_id=ORG,
        display_name="adapter-" + "a" * 64,
        source_type=source_type,
        source_uri=source_uri,
        model_family="llama",
        base_model_revision=p2.REVISION,
        weights_digest=p2.BASE_DIGEST,
        license_id="apache-2.0",
        license_accepted_by=ACCEPTED_BY,
        license_accepted_at=datetime.now(UTC),
        trust_remote_code_allowed=False,
        required_python_packages_json=[],
        minimum_gpu_profile_json={},
        status="ready",
    )


PACKAGE_URI = (
    f"s3://sovra-training/organizations/{ORG}/adapter-packages/{uuid.uuid4()}/manifest.json"
)
BASE_URI = f"s3://sovra-artifacts/organizations/{ORG}/artifacts/{uuid.uuid4()}/manifest.json"


def adapter_base_suite() -> None:
    """A: the package's artifact row is refused as a base by the classifier, so by experiment
    creation (`artifact_not_trainable`), and by the worker's base load
    (`base_is_adapter_package`)."""
    for label, source_type, uri, expected in (
        ("the URI the package writer stores", "private_s3", PACKAGE_URI, True),
        ("a base artifact's manifest", "private_s3", BASE_URI, False),
        ("another source type at a package URI", "huggingface", PACKAGE_URI, False),
        (
            "a segment that only starts with the resource",
            "private_s3",
            PACKAGE_URI.replace("adapter-packages", "adapter-packages-old"),
            False,
        ),
        (
            "the resource as the bucket name only",
            "private_s3",
            "s3://adapter-packages/organizations/x/artifacts/y/m.json",
            False,
        ),
        ("no s3 scheme", "private_s3", PACKAGE_URI.removeprefix("s3://"), False),
        ("the source type in capitals", "PRIVATE_S3", PACKAGE_URI, False),
        ("the source type padded", " private_s3 ", PACKAGE_URI, False),
        ("not text", "private_s3", None, False),
    ):
        check(
            f"A1 is_adapter_package for {label}: {expected}",
            api.is_adapter_package(source_type, uri) is expected,
        )
    check(
        "A1 the package writer stores under the resource the predicate names",
        apr.RESOURCE_TYPE == api.ADAPTER_PACKAGE_RESOURCE == "adapter-packages",
    )
    reconciliation = AliasReconciliationResult(
        models=(), model_count=0, reconciled_at=datetime.now(UTC)
    )
    for label, artifact, capability in (
        ("an adapter package", _artifact(PACKAGE_URI), "unknown"),
        ("a ready licensed base (control)", _artifact(BASE_URI), "trainable_open_weight"),
    ):
        got = tcc.classify_training_capability(
            model_id=str(artifact.id),
            organization_id=ORG,
            reconciliation=reconciliation,
            artifact=artifact,
        )
        check(
            f"A2 the classifier: {label} is {capability} (got {got.capability.value})",
            got.capability.value == capability,
        )
    for label, artifact, capability in (
        ("an adapter package", _artifact(PACKAGE_URI), "unknown"),
        ("a ready licensed base (control)", _artifact(BASE_URI), "trainable_open_weight"),
    ):
        saved = tes.get_artifact
        tes_any: Any = tes
        tes_any.get_artifact = lambda _s, _c, _i, a=artifact: a
        try:
            no_session: Any = None  # the stubbed get_artifact reads nothing
            facts = tes._artifact_facts(
                no_session, tes.TenantContext(organization_id=ORG), artifact.id
            )
        finally:
            tes_any.get_artifact = saved
        check(
            f"A3 experiment creation's artifact facts: {label} is {capability} "
            f"(got {facts.capability})",
            facts.capability == capability,
        )
    expect(
        "A4 the worker's base load refuses an adapter package",
        lambda: bal._check_job_against_record(None, _artifact(PACKAGE_URI)),
        "base_is_adapter_package",
        "adapter_package_is_not_base_weights",
    )
    try:
        bal._check_job_against_record(None, _artifact(BASE_URI))
        passed: object = True
    except bal.BaseArtifactLoadError as exc:
        passed = exc.code
    check(f"A4 ...and loads a real base's record (control: {passed})", passed is True)
    check("A5 the refusal is a declared code", "base_is_adapter_package" in bal.ERROR_CODES)


# -- E: the worker's package configuration ------------------------------------------------------

ENV = {
    "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app@localhost:5432/factory",
    "SOVRA_STORAGE_S3_SCHEME": "http",
    "SOVRA_STORAGE_S3_HOST": "localhost",
    "SOVRA_STORAGE_S3_PORT": "8333",
    "SOVRA_STORAGE_S3_REGION": "us-east-1",
    "SOVRA_STORAGE_S3_ACCESS_KEY": "access",
    "SOVRA_STORAGE_S3_SECRET_KEY": "secret-value",
    "SOVRA_TRAINING_OBJECT_STORE_BUCKET": "sovra-training",
    "SOVRA_ADAPTER_PACKAGE_SSE_C_KEY": base64.b64encode(b"p" * 32).decode(),
}


def _bound_url(packager: jp.StoragePackager) -> bool:
    """The database the packager's sessions bind to is the configured URL exactly."""
    factory: Any = packager.session_factory
    bound: str = factory.kw["bind"].url.render_as_string(hide_password=False)
    return bound == ENV["SOVRA_DATABASE_URL"]


def environment_suite() -> None:
    """E: `packager_from_environment`: everything it needs, or why it has none."""
    packager = jp.packager_from_environment(ENV, request_id="req-e")
    check(
        "E1 a configured worker has the real packager: its bucket, endpoint and 32-byte key",
        isinstance(packager, jp.StoragePackager)
        and packager.storage.bucket == "sovra-training"
        and packager.storage.sse_c_key == b"p" * 32
        and (packager.storage.endpoint.scheme, packager.storage.endpoint.host)
        == ("http", "localhost")
        and packager.storage.endpoint.port == 8333
        and packager.storage.endpoint.region == "us-east-1"
        and packager.storage.credentials.access_key == "access"
        and packager.storage.credentials.secret_key == "secret-value"
        and packager.request_id == "req-e",
    )
    check(
        "E2 the key is never echoed",
        isinstance(packager, jp.StoragePackager)
        and ENV["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"] not in repr(packager)
        and "pppp" not in repr(packager),
    )
    cases: list[tuple[str, dict[str, str], str]] = [
        ("no database", {"SOVRA_DATABASE_URL": ""}, "database_not_configured"),
        ("a blank database", {"SOVRA_DATABASE_URL": "  "}, "database_not_configured"),
        ("no key", {"SOVRA_ADAPTER_PACKAGE_SSE_C_KEY": ""}, "package_key_missing"),
        (
            "a key that is not base64",
            {"SOVRA_ADAPTER_PACKAGE_SSE_C_KEY": "not base64!!"},
            "package_key_invalid",
        ),
        (
            "a 16-byte key",
            {"SOVRA_ADAPTER_PACKAGE_SSE_C_KEY": base64.b64encode(b"p" * 16).decode()},
            "package_key_invalid",
        ),
        (
            "a 33-byte key",
            {"SOVRA_ADAPTER_PACKAGE_SSE_C_KEY": base64.b64encode(b"p" * 33).decode()},
            "package_key_invalid",
        ),
        (
            "an invalid bucket name",
            {"SOVRA_TRAINING_OBJECT_STORE_BUCKET": "Not_A_Bucket"},
            "object_store_settings_invalid",
        ),
        ("another scheme", {"SOVRA_STORAGE_S3_SCHEME": "ftp"}, "object_store_settings_invalid"),
        (
            "a port that is not a number",
            {"SOVRA_STORAGE_S3_PORT": "x"},
            "object_store_settings_invalid",
        ),
        ("port 0", {"SOVRA_STORAGE_S3_PORT": "0"}, "object_store_settings_invalid"),
        ("port 65536", {"SOVRA_STORAGE_S3_PORT": "65536"}, "object_store_settings_invalid"),
    ]
    cases += [
        (f"no {var}", {var: ""}, "object_store_settings_missing")
        for var in sorted(v for v in ENV if v.startswith("SOVRA_STORAGE_S3_"))
        + ["SOVRA_TRAINING_OBJECT_STORE_BUCKET"]
    ]
    for label, change, reason in cases:
        got = jp.packager_from_environment({**ENV, **change}, request_id="req-e")
        check(
            f"E3 {label}: unconfigured, {reason} (got {got!r})",
            isinstance(got, tj.PackagerUnconfigured) and got.reason == reason,
        )
    check(
        "E4 the highest port is a port",
        isinstance(
            jp.packager_from_environment({**ENV, "SOVRA_STORAGE_S3_PORT": "65535"}, request_id="r"),
            jp.StoragePackager,
        ),
    )
    check("E5 the key's variable name", jp.SSE_C_KEY_ENV == "SOVRA_ADAPTER_PACKAGE_SSE_C_KEY")
    padded = jp.packager_from_environment(
        {name: f"  {value}  " for name, value in ENV.items()}, request_id="req-e"
    )
    check(
        "E6 every setting padded with spaces on both sides reads as the setting itself",
        isinstance(padded, jp.StoragePackager)
        and padded.storage.endpoint.port == 8333
        and padded.storage.endpoint.host == "localhost"
        and padded.storage.bucket == "sovra-training"
        and padded.storage.sse_c_key == b"p" * 32
        and _bound_url(padded),
    )
    first, second = cli._adapter_packager(ENV), cli._adapter_packager(ENV)
    check(
        "E7 the worker's own packager seam: the real packager, a new request id per run",
        isinstance(first, jp.StoragePackager)
        and isinstance(second, jp.StoragePackager)
        and first.request_id.startswith("training-job-run-")
        and str(uuid.UUID(first.request_id.removeprefix("training-job-run-")))
        == first.request_id.removeprefix("training-job-run-")
        and first.request_id != second.request_id
        and first.storage.bucket == "sovra-training",
    )
    unconfigured = cli._adapter_packager({})
    check(
        f"E8 ...and with nothing configured, why it has none ({unconfigured!r})",
        unconfigured == tj.PackagerUnconfigured("database_not_configured"),
    )


def main() -> None:
    special_token_suite()
    facts_suite()
    record_suite()
    environment_suite()
    prepare_facts_suite()
    adapter_base_suite()
    run_path_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
