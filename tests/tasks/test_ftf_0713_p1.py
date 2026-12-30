#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0713-P1 -- the checkpoint hash manifest and the full-resume eligibility judge.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0713_p1.py` (needs the `axolotl` extra: suite
S runs the supervisor on a real compiled FTF-R003 fixture job with a stand-in trainer).

- M (`checkpoint_manifest.build_manifest`, pure): every identity is in the manifest (base manifest,
  component lock, dependency tuple, each dataset's role / split identity / file hash / counts, the
  training and engine config hashes, every published file by name / size / sha256, the dataloader
  position); the manifest hashes itself canonically; a held-out role is refused (Law 12).
- E (eligibility from the files as published): a checkpoint missing the optimizer, scheduler, RNG
  state, trainer state, training arguments or adapter is not eligible, one typed reason each; a
  config whose data order is not reproducible is not eligible; the final artifact is adapter-only
  and never eligible.
- R (`resume_eligibility` on a publication document): no manifest -> `manifest_absent` (never an
  error, never eligible); a manifest edited after hashing -> `manifest_tampered`; a manifest with a
  section missing or extra, or an unreadable shape -> `manifest_partial`; a manifest whose
  identities or files differ from the publication's -> `manifest_differs_from_publication`; an
  unknown or twice-listed step -> `checkpoint_not_in_manifest`; a re-hashed entry that claims more
  than its own files give -> `manifest_inconsistent`.
- S (wired, Law 7): a supervised run's `publication.json` carries the manifest built from what it
  published, the receipt carries its sha256, every key FTF-R003-P4's `published_state` reads is
  unchanged, and its checkpoints are eligible; an output with a symbolic link is never published.
- X (the live resume, `supervisor.resume_axolotl_run`): a resume runs only from a checkpoint the
  manifest judges eligible. Refused as `resume_incompatible`, with nothing compiled or launched: a
  file changed, missing or added after publication; a symbolic link; the manifest removed, edited,
  partial, or no longer the publication's; an adapter-only checkpoint, also when its publication
  and manifest were rewritten to match or to claim eligibility.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p3_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p3.py"
)
assert _spec is not None and _spec.loader is not None
t3: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p3_task"] = t3
_spec.loader.exec_module(t3)  # helpers only; its suites do not run
t2 = t3.t2

# Imported by name so the mutation gate runs this file against mutants of the modules it proves.
from workers.training.adapters.axolotl_adapter import checkpoint_manifest as cm  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0713-P1"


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


@dataclasses.dataclass(frozen=True)
class Dataset:
    role: str
    role_sha256: str
    path: Path
    sha256: str
    rows: int
    tokens: int
    supervised_tokens: int


DATASETS = (
    Dataset("train", "a" * 64, Path("/job/axolotl/train.jsonl"), "b" * 64, 16, 400, 90),
    Dataset("validation", "c" * 64, Path("/job/axolotl/validation.jsonl"), "d" * 64, 2, 50, 10),
)
CONFIG = {"seed": 7, "sample_packing": False, "dataloader_num_workers": 0}
FULL = tuple(
    (name, 10 + i, f"{i:064x}")
    for i, name in enumerate(
        sorted(
            (
                "adapter_config.json",
                "adapter_model.safetensors",
                "optimizer.pt",
                "rng_state.pth",
                "scheduler.pt",
                "trainer_state.json",
                "training_args.bin",
            )
        )
    )
)
ARTIFACT = (("adapter_config.json", 5, "e" * 64), ("adapter_model.safetensors", 6, "f" * 64))


def build(**over: Any) -> cm.PublishedManifest:
    kwargs: dict[str, Any] = {
        "training_config_sha256": "1" * 64,
        "config_sha256": "2" * 64,
        "component_lock_sha256": "3" * 64,
        "dependency_tuple": {"torch": "2.14", "axolotl": "0.21.1"},
        "base_manifest_sha256": "4" * 64,
        "datasets": DATASETS,
        "config": CONFIG,
        "checkpoints": [(8, FULL), (4, FULL)],
        "artifact": ARTIFACT,
    }
    kwargs.update(over)
    return cm.build_manifest(**kwargs)


def manifest_suite() -> None:
    built = build()
    doc = built.document
    check("M1 schema", doc["schema"] == cm.MANIFEST_SCHEMA)
    check(
        "M2 model identities",
        doc["model"]
        == {
            "base_manifest_sha256": "4" * 64,
            "component_lock_sha256": "3" * 64,
            "dependency_tuple": {"axolotl": "0.21.1", "torch": "2.14"},
        },
    )
    check(
        "M3 data identities: role, split identity, file, hash, rows, tokens",
        doc["data"]
        == [
            {
                "role": d.role,
                "role_sha256": d.role_sha256,
                "file": d.path.name,
                "sha256": d.sha256,
                "rows": d.rows,
                "tokens": d.tokens,
                "supervised_tokens": d.supervised_tokens,
            }
            for d in DATASETS
        ],
    )
    check(
        "M4 config identities",
        doc["config"] == {"training_config_sha256": "1" * 64, "config_sha256": "2" * 64},
    )
    check(
        "M5 checkpoints in step order, each with every published file by name, size and hash",
        [c["step"] for c in doc["checkpoints"]] == [4, 8]
        and all(c["files"] == sorted(list(f) for f in FULL) for c in doc["checkpoints"]),
    )
    check(
        "M6 the dataloader position a resume restores",
        doc["checkpoints"][0]["dataloader_position"]
        == {"global_step": 4, "seed": 7, "sample_packing": False, "dataloader_num_workers": 0},
    )
    check(
        "M7 the manifest hashes itself canonically",
        built.sha256 == doc["manifest_sha256"] == cm.manifest_sha256(doc),
    )
    check(
        "M7a only the field named exactly manifest_sha256 is left out of the hash",
        all(
            cm.manifest_sha256({**doc, key: "x"}) != built.sha256
            for key in ("MANIFEST_SHA256", " manifest_sha256", "manifest_sha256 ")
        ),
    )
    check(
        "M7b any identity changes the hash",
        all(
            build(**{key: value}).sha256 != built.sha256
            for key, value in (
                ("base_manifest_sha256", "9" * 64),
                ("training_config_sha256", "9" * 64),
                ("config_sha256", "9" * 64),
                ("component_lock_sha256", "9" * 64),
                ("dependency_tuple", {"torch": "2.15", "axolotl": "0.21.1"}),
                ("datasets", (dataclasses.replace(DATASETS[0], sha256="9" * 64), DATASETS[1])),
                (
                    "checkpoints",
                    [(4, FULL), (8, FULL[:-1] + (("training_args.bin", 1, "9" * 64),))],
                ),
                ("artifact", ARTIFACT[:1]),
            )
        ),
    )
    for role in ("final_qualification", "test", "Train", "development_eval"):
        held_out = (DATASETS[0], dataclasses.replace(DATASETS[1], role=role))
        expect(
            f"M8 a {role!r} dataset never enters the manifest (Law 12)",
            functools.partial(build, datasets=held_out),
            "held_out_data_refused",
            "only_train_and_validation_roles",
        )


def eligibility_suite() -> None:
    eligible = build().document["checkpoints"][0]
    check(
        "E1 a checkpoint with every resume file and a reproducible order is eligible",
        eligible["full_resume_eligible"] is True and eligible["not_eligible_reasons"] == [],
    )
    for name, reason in (
        ("optimizer.pt", "optimizer_state_missing"),
        ("scheduler.pt", "scheduler_state_missing"),
        ("rng_state.pth", "rng_state_missing"),
        ("trainer_state.json", "trainer_state_missing"),
        ("training_args.bin", "training_arguments_missing"),
        ("adapter_model.safetensors", "adapter_missing"),
        ("adapter_config.json", "adapter_missing"),
    ):
        files = tuple(f for f in FULL if f[0] != name)
        entry = build(checkpoints=[(4, files)]).document["checkpoints"][0]
        check(
            f"E2 without {name} the checkpoint is not eligible ({reason})",
            entry["full_resume_eligible"] is False and entry["not_eligible_reasons"] == [reason],
        )
    adapter_only = build(checkpoints=[(4, ARTIFACT)]).document["checkpoints"][0]
    check(
        "E3 an adapter-only checkpoint is not eligible, one reason per missing state",
        adapter_only["full_resume_eligible"] is False
        and adapter_only["not_eligible_reasons"]
        == sorted(
            [
                "optimizer_state_missing",
                "rng_state_missing",
                "scheduler_state_missing",
                "trainer_state_missing",
                "training_arguments_missing",
            ]
        ),
    )
    for label, config in (
        ("sample packing on", {**CONFIG, "sample_packing": True}),
        ("dataloader workers", {**CONFIG, "dataloader_num_workers": 2}),
        ("sample packing not stated", {**CONFIG, "sample_packing": None}),
        ("no integer seed", {**CONFIG, "seed": None}),
        ("a boolean seed", {**CONFIG, "seed": True}),
    ):
        entry = build(config=config).document["checkpoints"][0]
        check(
            f"E4 {label}: the data order is not reproducible, not eligible",
            entry["full_resume_eligible"] is False
            and entry["not_eligible_reasons"] == ["dataloader_order_not_reproducible"],
        )
    artifact = build().document["artifact"]
    check(
        "E5 the final artifact is a valid adapter-only publication, never eligible",
        artifact["full_resume_eligible"] is False
        and artifact["not_eligible_reasons"] == ["adapter_only"]
        and artifact["files"] == sorted(list(f) for f in ARTIFACT),
    )


def publication(
    manifest: cm.PublishedManifest | None, files: Sequence[tuple[str, int, str]] = FULL
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "generation": 1,
        "training_config_sha256": "1" * 64,
        "config_sha256": "2" * 64,
        "component_lock_sha256": "3" * 64,
        "base_manifest_sha256": "4" * 64,
        "checkpoints": [{"step": 4, "files": [list(f) for f in files]}],
    }
    if manifest is not None:
        document["manifest"] = json.loads(json.dumps(dict(manifest.document)))
    return document


def rehashed(document: dict[str, Any], edit: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    """`document` with its manifest edited and the manifest's own hash recomputed to match."""
    changed = copy.deepcopy(document)
    edit(changed["manifest"])
    changed["manifest"]["manifest_sha256"] = cm.manifest_sha256(changed["manifest"])
    return changed


def _drop(section: str, manifest: dict[str, Any]) -> object:
    return manifest.pop(section)


def _on_first_entry(edit: Callable[[dict[str, Any]], object], manifest: dict[str, Any]) -> object:
    return edit(manifest["checkpoints"][0])


def reader_suite() -> None:
    good = publication(build(checkpoints=[(4, FULL)]))
    check(
        "R1 an eligible checkpoint reads as eligible", cm.resume_eligibility(good, 4) == (True, ())
    )
    check(
        "R2 an older publication without a manifest is not eligible, never an error",
        cm.resume_eligibility(publication(None), 4) == (False, ("manifest_absent",)),
    )
    for label, value in (("not an object", ["x"]), ("another schema", {"schema": "v0"})):
        doc = {**good, "manifest": value}
        check(
            f"R2b a manifest {label} reads as absent",
            cm.resume_eligibility(doc, 4) == (False, ("manifest_absent",)),
        )
    lacking = publication(build(checkpoints=[(4, ARTIFACT)]), ARTIFACT)
    check(
        "R3 a not-eligible checkpoint reads as not eligible with its reasons",
        cm.resume_eligibility(lacking, 4)[0] is False
        and "optimizer_state_missing" in cm.resume_eligibility(lacking, 4)[1],
    )
    forged = copy.deepcopy(lacking)
    forged["manifest"]["checkpoints"][0]["full_resume_eligible"] = True
    forged["manifest"]["checkpoints"][0]["not_eligible_reasons"] = []
    check(
        "R4 a manifest edited after hashing (claiming eligibility) is tampered",
        cm.resume_eligibility(forged, 4) == (False, ("manifest_tampered",)),
    )
    swapped = copy.deepcopy(good)
    swapped["checkpoints"][0]["files"][0][2] = "9" * 64
    check(
        "R5 a publication whose files differ from the manifest's is not eligible",
        cm.resume_eligibility(swapped, 4) == (False, ("manifest_differs_from_publication",)),
    )
    for label, flag, reasons in (
        ("false with no reasons", False, []),
        ("true with a reason", True, ["optimizer_state_missing"]),
    ):
        flagged = copy.deepcopy(good)
        flagged["manifest"]["checkpoints"][0]["full_resume_eligible"] = flag
        flagged["manifest"]["checkpoints"][0]["not_eligible_reasons"] = reasons
        flagged["manifest"]["manifest_sha256"] = cm.manifest_sha256(flagged["manifest"])
        check(
            f"R13 a consistently hashed entry whose flag is {label} is not eligible",
            cm.resume_eligibility(flagged, 4) == (False, ("manifest_inconsistent",)),
        )
    check(
        "R14 a publication that is not an object is not eligible, never an error",
        cm.resume_eligibility([], 4) == (False, ("manifest_absent",)),  # type: ignore[arg-type]
    )
    check(
        "R6 a step the manifest does not list",
        cm.resume_eligibility(good, 8) == (False, ("checkpoint_not_in_manifest",)),
    )
    twice = rehashed(good, lambda m: m["checkpoints"].append(copy.deepcopy(m["checkpoints"][0])))
    check(
        "R6b a step the manifest lists twice",
        cm.resume_eligibility(twice, 4) == (False, ("checkpoint_not_in_manifest",)),
    )
    for section in sorted(cm._SECTIONS - {"schema", "manifest_sha256"}):
        partial = rehashed(good, functools.partial(_drop, section))
        check(
            f"R7 a re-hashed manifest without its {section} section is partial",
            cm.resume_eligibility(partial, 4) == (False, ("manifest_partial",)),
        )
    check(
        "R7b a re-hashed manifest with a section it should not have is partial",
        cm.resume_eligibility(rehashed(good, lambda m: m.update(extra=1)), 4)
        == (False, ("manifest_partial",)),
    )
    check(
        "R7c a manifest without its own hash is tampered",
        cm.resume_eligibility(
            {
                **good,
                "manifest": {k: v for k, v in good["manifest"].items() if k != "manifest_sha256"},
            },
            4,
        )
        == (False, ("manifest_tampered",)),
    )
    for label, edit in (
        ("checkpoints is not a list", lambda m: m.update(checkpoints=7)),
        ("a checkpoint entry is not an object", lambda m: m.update(checkpoints=["x"])),
        ("an entry has no files", lambda m: m["checkpoints"][0].pop("files")),
        ("an entry's files are not triples", lambda m: m["checkpoints"][0].update(files=[["a"]])),
        (
            "an entry has no dataloader position",
            lambda m: m["checkpoints"][0].pop("dataloader_position"),
        ),
        (
            "its position is not an object",
            lambda m: m["checkpoints"][0].update(dataloader_position=3),
        ),
        ("its model section is not an object", lambda m: m.update(model=[])),
        ("its config section lacks an identity", lambda m: m["config"].pop("config_sha256")),
    ):
        got = cm.resume_eligibility(rehashed(good, edit), 4)
        check(f"R8 a re-hashed manifest where {label} is not eligible (got {got})", got[0] is False)
    for label, document in (
        ("no checkpoints", {k: v for k, v in good.items() if k != "checkpoints"}),
        ("checkpoints that are not objects", {**good, "checkpoints": [4]}),
        ("the step twice", {**good, "checkpoints": good["checkpoints"] * 2}),
        ("no entry for the step", {**good, "checkpoints": []}),
    ):
        got = cm.resume_eligibility(document, 4)
        check(f"R8b a publication with {label} is not eligible (got {got})", got[0] is False)
    check(
        "R9a the identities compared are the four the publication records",
        sorted(cm._PUBLICATION_IDENTITIES)
        == [
            "base_manifest_sha256",
            "component_lock_sha256",
            "config_sha256",
            "training_config_sha256",
        ],
    )
    for name in cm._PUBLICATION_IDENTITIES:
        for label, other in (("another", {**good, name: "9" * 64}), ("no", dict(good))):
            if label == "no":
                del other[name]
            check(
                f"R9 a publication with {label} {name} than the manifest's",
                cm.resume_eligibility(other, 4) == (False, ("manifest_differs_from_publication",)),
            )
    for label, edit in (
        (
            "claims eligibility its files do not give",
            lambda m: m["checkpoints"][0].update(
                full_resume_eligible=True, not_eligible_reasons=[]
            ),
        ),
        ("drops one of its reasons", lambda m: m["checkpoints"][0]["not_eligible_reasons"].pop()),
        ("has no eligibility flag", lambda m: m["checkpoints"][0].pop("full_resume_eligible")),
    ):
        check(
            f"R10 a re-hashed adapter-only entry that {label} is inconsistent",
            cm.resume_eligibility(rehashed(lacking, edit), 4)
            == (False, ("manifest_inconsistent",)),
        )
    for label, edit in (
        ("says not eligible with no reason", lambda e: e.update(full_resume_eligible=False)),
        ("records another global step", lambda e: e["dataloader_position"].update(global_step=5)),
        ("records a position field of its own", lambda e: e["dataloader_position"].update(x=1)),
        (
            "records sample packing but claims eligibility",
            lambda e: e["dataloader_position"].update(sample_packing=True),
        ),
        ("carries a field of its own", lambda e: e.update(note="trusted")),
    ):
        check(
            f"R10b a re-hashed full entry that {label} is inconsistent",
            cm.resume_eligibility(rehashed(good, functools.partial(_on_first_entry, edit)), 4)
            == (False, ("manifest_inconsistent",)),
        )
    unordered = publication(
        build(checkpoints=[(4, FULL)], config={**CONFIG, "sample_packing": True})
    )
    check(
        "R11 a checkpoint whose data order is not reproducible reads as not eligible",
        cm.resume_eligibility(unordered, 4) == (False, ("dataloader_order_not_reproducible",)),
    )
    check(
        "R12 the files a full resume restores are the ones the supervisor requires of a checkpoint",
        set(cm._RESUME_FILES) == set(sv.REQUIRED_CHECKPOINT_FILES),
    )


def supervisor_suite() -> None:
    _case, compiled, job = t2.compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftf0713-rec-"))
    source = t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0713-syn-")) / "output")
    receipt = t2.supervise(compiled, job, t3.trainer(source, out, record))
    document = json.loads(receipt.publication_path.read_text())
    manifest = document.get("manifest")
    check("S1 the publication carries the manifest", isinstance(manifest, dict))
    if not isinstance(manifest, dict):
        return
    check(
        "S2 the receipt carries the manifest's own sha256",
        receipt.manifest_sha256 == manifest["manifest_sha256"] == cm.manifest_sha256(manifest),
    )
    check(
        "S3 its checkpoints are the published ones, file for file",
        [c["step"] for c in manifest["checkpoints"]] == [c.step for c in receipt.checkpoints]
        and all(
            m["files"] == sorted(list(f) for f in c.files)
            for m, c in zip(manifest["checkpoints"], receipt.checkpoints, strict=True)
        ),
    )
    check(
        "S4 its identities are the run's",
        manifest["config"]["training_config_sha256"] == compiled.training_config_sha256
        and manifest["config"]["config_sha256"] == compiled.config_sha256
        and manifest["model"]["base_manifest_sha256"] == receipt.base_manifest_sha256
        and manifest["model"]["component_lock_sha256"] == receipt.component_lock_sha256
        and [d["sha256"] for d in manifest["data"]] == [d.sha256 for d in compiled.datasets],
    )
    check(
        "S4b the model identity carries the run's dependency tuple",
        bool(receipt.dependency_tuple)
        and manifest["model"]["dependency_tuple"] == dict(receipt.dependency_tuple),
    )
    check(
        "S4c the artifact listing is the published adapter, file for file",
        bool(receipt.artifact.files)
        and manifest["artifact"]["files"] == sorted(list(f) for f in receipt.artifact.files)
        and manifest["artifact"]["files"] == sorted(document["artifact"]["files"]),
    )
    check(
        "S5 the run's checkpoints are eligible for a full resume",
        all(cm.resume_eligibility(document, c.step) == (True, ()) for c in receipt.checkpoints),
    )
    check(
        "S6 every key FTF-R003-P4's published_state reads is unchanged",
        type(document.get("generation")) is int
        and document.get("training_config_sha256") == compiled.training_config_sha256
        and type(document.get("artifact", {}).get("files")) is list
        and all(
            type(c.get("step")) is int and type(c.get("files")) is list
            for c in document.get("checkpoints", [])
        ),
    )


def held_out_supervisor_suite() -> None:
    _case, compiled, job = t2.compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftf0713-ho-rec-"))
    source = t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0713-ho-syn-")) / "output")
    held_out = dataclasses.replace(
        compiled,
        datasets=tuple(
            dataclasses.replace(d, role="final_qualification") if d.role == "validation" else d
            for d in compiled.datasets
        ),
    )
    refusal: object = None
    try:
        t2.supervise(held_out, job, t3.trainer(source, out, record))
    except Exception as exc:  # noqa: BLE001
        refusal = exc
    check(
        "S7 a run whose inputs list a held-out split is the supervisor's typed refusal "
        f"held_out_data_refused/only_train_and_validation_roles (got {refusal!r})",
        isinstance(refusal, sv.AxolotlRunError)
        and (refusal.code, refusal.reason)
        == ("held_out_data_refused", "only_train_and_validation_roles"),
    )
    check(
        "S7b no publication was written and the output is quarantined",
        not (job / "publication.json").exists()
        and not (job / "publication.json.tmp").exists()
        and not out.exists()
        and (job / "quarantine").is_dir(),
    )


def symbolic_link_publication_suite() -> None:
    for label, relative in (
        ("a checkpoint file", "checkpoint-4/optimizer.pt"),
        ("an output file", "README.md"),
        ("a checkpoint directory", "checkpoint-4"),
    ):
        _case, compiled, job = t2.compiled_job()
        source = t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0713-ln-syn-")) / "output")
        aside = Path(tempfile.mkdtemp(prefix="ftf0713-ln-aside-")) / "target"
        shutil.move(source / relative, aside)
        (source / relative).symlink_to(aside)  # same content, reached through a link
        record = Path(tempfile.mkdtemp(prefix="ftf0713-ln-rec-"))
        expect(
            f"S8 a run whose output has {label} that is a symbolic link is never published",
            functools.partial(
                t2.supervise, compiled, job, t3.trainer(source, job / "output", record)
            ),
            "partial_checkpoint",
            "output_contains_a_symbolic_link",
        )
        check(
            f"S8b {label}: no publication, the output quarantined",
            not (job / "publication.json").exists()
            and not (job / "output").exists()
            and (job / "quarantine").is_dir(),
        )


def resume_suite() -> None:
    _case, compiled, job = t2.compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftf0713-res-rec-"))
    first = t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0713-res-a-")) / "output", (4,))
    t2.supervise(compiled, job, t3.trainer(first, out, record))
    full = t2.synthetic_output(Path(tempfile.mkdtemp(prefix="ftf0713-res-b-")) / "output")
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    resumer = t3.trainer(full, out, record)
    publication_path = job / "publication.json"
    checkpoint = out / "checkpoint-4"
    original = publication_path.read_text()
    document = json.loads(original)
    launched = (record / "launches").read_text()
    configs = sorted(p.name for p in (job / "axolotl").iterdir())
    resume = functools.partial(
        sv.resume_axolotl_run,
        compiled,
        job_directory=job,
        step=4,
        device="cpu",
        wall_clock_seconds=120,
        interpreter=resumer,
    )

    def refused(label: str, reason: str) -> None:
        expect(f"X {label}", resume, "resume_incompatible", reason)
        check(
            f"X {label}: nothing compiled, nothing launched",
            (record / "launches").read_text() == launched
            and sorted(p.name for p in (job / "axolotl").iterdir()) == configs,
        )

    def with_publication(label: str, changed: dict[str, Any], reason: str) -> None:
        publication_path.write_text(json.dumps(changed))
        refused(label, reason)
        publication_path.write_text(original)

    # The checkpoint's files, against what was published (FTF-R003-P3's check, kept as the one
    # implementation; pinned here because the manifest's files are those same published files).
    optimizer = checkpoint / "optimizer.pt"
    content = optimizer.read_bytes()
    optimizer.write_bytes(content[:-1] + b"?")  # same size, other content
    refused(
        "X1 a checkpoint file changed after publication", "checkpoint_changed_since_publication"
    )
    optimizer.unlink()
    refused("X2 a file missing from the checkpoint", "checkpoint_changed_since_publication")
    optimizer.write_bytes(content)
    (checkpoint / "extra.bin").write_bytes(b"x")
    refused("X3 an extra file in the checkpoint", "checkpoint_changed_since_publication")
    (checkpoint / "extra.bin").unlink()
    aside = Path(tempfile.mkdtemp(prefix="ftf0713-res-aside-")) / "optimizer.pt"
    shutil.move(optimizer, aside)
    optimizer.symlink_to(aside)  # the same bytes, through a link: every hash still matches
    refused("X4 a symbolic link in the checkpoint", "checkpoint_contains_a_symbolic_link")
    optimizer.unlink()
    shutil.move(aside, optimizer)
    elsewhere = Path(tempfile.mkdtemp(prefix="ftf0713-res-moved-")) / "checkpoint-4"
    shutil.move(checkpoint, elsewhere)
    checkpoint.symlink_to(elsewhere, target_is_directory=True)
    refused(
        "X4b a checkpoint directory that is a symbolic link", "checkpoint_contains_a_symbolic_link"
    )
    checkpoint.unlink()
    shutil.move(elsewhere, checkpoint)

    # The manifest itself.
    without = {k: v for k, v in document.items() if k != "manifest"}
    with_publication(
        "X5 a resume that skips the manifest (an older publication without one)",
        without,
        "not_full_resume_eligible_manifest_absent",
    )
    edited = copy.deepcopy(document)
    edited["manifest"]["data"][0]["rows"] += 1
    with_publication(
        "X6 the manifest edited after it was hashed",
        edited,
        "not_full_resume_eligible_manifest_tampered",
    )
    with_publication(
        "X7 a partial manifest (re-hashed, its data section gone)",
        rehashed(document, lambda m: m.pop("data")),
        "not_full_resume_eligible_manifest_partial",
    )
    # A file and the publication's list changed together: the manifest still has the real hashes.
    optimizer.write_bytes(content[:-1] + b"?")
    relisted = copy.deepcopy(document)
    relisted["checkpoints"][0]["files"] = [list(f) for f in sv._publish(checkpoint, 4).files]
    with_publication(
        "X8 a file and the publication's file list changed together",
        relisted,
        "not_full_resume_eligible_manifest_differs_from_publication",
    )
    optimizer.write_bytes(content)

    # An adapter-only checkpoint offered as a full-resume checkpoint.
    kept = Path(tempfile.mkdtemp(prefix="ftf0713-res-kept-"))
    for name in sv.REQUIRED_CHECKPOINT_FILES:
        if name not in sv.REQUIRED_ARTIFACT_FILES:
            shutil.move(checkpoint / name, kept / name)
    adapter_files = sv._publish(checkpoint, 4).files
    adapter_only = [list(f) for f in adapter_files]
    honest = copy.deepcopy(document)
    honest["checkpoints"][0]["files"] = adapter_only
    honest["manifest"] = dict(
        cm.build_manifest(
            training_config_sha256=document["training_config_sha256"],
            config_sha256=document["config_sha256"],
            component_lock_sha256=document["component_lock_sha256"],
            dependency_tuple=document["manifest"]["model"]["dependency_tuple"],
            base_manifest_sha256=document["base_manifest_sha256"],
            datasets=compiled.datasets,
            config=compiled.config,
            checkpoints=[(4, adapter_files)],
            artifact=[tuple(f) for f in document["artifact"]["files"]],
        ).document
    )
    with_publication(
        "X9 an adapter-only checkpoint whose publication and manifest say so",
        honest,
        "not_full_resume_eligible_optimizer_state_missing",
    )
    with_publication(
        "X10 an adapter-only checkpoint whose re-hashed manifest claims full-resume eligibility",
        rehashed(
            honest,
            lambda m: m["checkpoints"][0].update(
                full_resume_eligible=True, not_eligible_reasons=[]
            ),
        ),
        "not_full_resume_eligible_manifest_inconsistent",
    )
    for name in sorted(p.name for p in kept.iterdir()):
        shutil.move(kept / name, checkpoint / name)

    # Restored byte for byte, the same resume runs, and publishes a manifest of its own.
    check(
        "X11 the publication is as the first run left it", publication_path.read_text() == original
    )
    receipt = resume()
    after = json.loads(publication_path.read_text())
    check(
        "X12 the resume from the eligible checkpoint completes as generation 2",
        receipt.status == "completed"
        and receipt.resumed_from_step == 4
        and receipt.publication_generation == 2
        and [c.step for c in receipt.checkpoints] == [4, 8],
    )
    check(
        "X13 its publication carries a new manifest, both checkpoints eligible",
        receipt.manifest_sha256 == after["manifest"]["manifest_sha256"]
        and receipt.manifest_sha256 != document["manifest"]["manifest_sha256"]
        and after["manifest"]["config"]["config_sha256"] == receipt.config_sha256
        and all(cm.resume_eligibility(after, step) == (True, ()) for step in (4, 8)),
    )


def main() -> None:
    try:
        manifest_suite()
        eligibility_suite()
        reader_suite()
        supervisor_suite()
        held_out_supervisor_suite()
        symbolic_link_publication_suite()
        resume_suite()
    except BaseException:
        # a wrongly accepted resume changes the job the next case needs: show what failed first
        print("\n".join(FAILURES))
        raise
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
