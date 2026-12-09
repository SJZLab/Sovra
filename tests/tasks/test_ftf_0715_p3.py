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

import copy
import functools
import hashlib
import importlib.util
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_0715_p1_task", ROOT / "tests" / "tasks" / "test_ftf_0715_p1.py"
)
assert _spec is not None and _spec.loader is not None
p1: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_0715_p1_task"] = p1
_spec.loader.exec_module(p1)  # helpers only; its suites do not run

sys.path.insert(0, str(ROOT / "tests" / "tasks"))
import ftf_r003_live as live  # noqa: E402

# Imported by name so the mutation gate runs this file against mutants of the modules it proves.
from workers.training import final_adapter_packaging as fp  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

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


def main() -> None:
    special_token_suite()
    facts_suite()
    record_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
