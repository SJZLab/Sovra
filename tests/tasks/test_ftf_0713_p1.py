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
  error, never eligible); a manifest edited after hashing -> `manifest_tampered`; a manifest whose
  files differ from the publication's -> `manifest_differs_from_publication`; an unknown step ->
  `checkpoint_not_in_manifest`.
- S (wired, Law 7): a supervised run's `publication.json` carries the manifest built from what it
  published, the receipt carries its sha256, every key FTF-R003-P4's `published_state` reads is
  unchanged, and its checkpoints are eligible.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import importlib.util
import json
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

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
        "checkpoints": [{"step": 4, "files": [list(f) for f in files]}],
    }
    if manifest is not None:
        document["manifest"] = json.loads(json.dumps(dict(manifest.document)))
    return document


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
        rehashed = copy.deepcopy(good)
        rehashed["manifest"]["checkpoints"][0]["full_resume_eligible"] = flag
        rehashed["manifest"]["checkpoints"][0]["not_eligible_reasons"] = reasons
        rehashed["manifest"]["manifest_sha256"] = cm.manifest_sha256(rehashed["manifest"])
        check(
            f"R7 a consistently hashed entry whose flag is {label} is not eligible",
            cm.resume_eligibility(rehashed, 4)[0] is False,
        )
    forged_adapter_only = copy.deepcopy(lacking)
    forged_adapter_only["manifest"]["checkpoints"][0]["full_resume_eligible"] = True
    forged_adapter_only["manifest"]["checkpoints"][0]["not_eligible_reasons"] = []
    forged_adapter_only["manifest"]["manifest_sha256"] = cm.manifest_sha256(
        forged_adapter_only["manifest"]
    )
    verdict = cm.resume_eligibility(forged_adapter_only, 4)
    check(
        "R8 a re-hashed manifest claiming an adapter-only checkpoint is eligible is not: the "
        f"reasons are re-derived from the published files (got {verdict})",
        verdict[0] is False
        and {"optimizer_state_missing", "rng_state_missing", "scheduler_state_missing"}
        <= set(verdict[1]),
    )
    check(
        "R9 a publication that is not an object is not eligible, never an error",
        cm.resume_eligibility([], 4) == (False, ("manifest_absent",)),  # type: ignore[arg-type]
    )
    check(
        "R6 a step the manifest does not list",
        cm.resume_eligibility(good, 8) == (False, ("checkpoint_not_in_manifest",)),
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
        "S7b no publication was written",
        not (job / "publication.json").exists() and not (job / "publication.json.tmp").exists(),
    )


def main() -> None:
    manifest_suite()
    eligibility_suite()
    reader_suite()
    supervisor_suite()
    held_out_supervisor_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
