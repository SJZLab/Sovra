#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0715-P1 -- the final adapter package: built and validated from a training publication.

Run: `uv run --no-sync python3 tests/tasks/test_ftf_0715_p1.py` (needs the `axolotl` extra: the
publication is written by the real supervisor on a compiled FTF-R003 fixture job with a stand-in
trainer; tests/integration/test_ftf_0715_p1_real_run.py packages a real CPU training run).

- A (`checkpoint_manifest.published_artifact`): the artifact's files are read only from a manifest
  that is present, whole, unedited, the publication's own, free of held-out roles and recording
  the artifact as adapter-only.
- P (`final_adapter_packaging.build_adapter_package`, the package): the five actual files, the
  base references, tokenizer revision, chat template digest, inherited license id, the publication
  and its checkpoint manifest, `full_resume_eligible: false`, a canonical self-hash, and the
  FTF-0304 digest that `app.artifacts.local_artifact_resolver` gives a materialised copy.
- N (refusals, typed): an absent file, an unresolved base revision, a file changed / added after
  publication, a symbolic link, a checkpoint offered as the artifact, a tampered / absent / partial
  manifest, a held-out role, another training config's publication, a base or chat template that
  is not the published / verified one.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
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
from workers.training import final_adapter_packaging as fp  # noqa: E402
from workers.training.adapters.axolotl_adapter import checkpoint_manifest as cm  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0715-P1"
TEMPLATE = (
    b"{% for m in messages %}<|im_start|>{{ m.role }}\n{{ m.content }}<|im_end|>\n{% endfor %}"
)
# What a trainer saves beside the adapter: its own tokenizer_config.json (a pad token and class
# the base's does not have) and the chat template. Its tokenizer.json is made per job from the
# base's (see `trainer_tokenizer`): re-serialised, so its bytes differ, with the same token ids.
TRAINER_FILES = {
    "tokenizer_config.json": (
        b'{"eos_token":"<|im_end|>","pad_token":"<|im_end|>","unk_token":"[UNK]"}'
    ),
    "chat_template.jinja": TEMPLATE,
}


def trainer_tokenizer(base_document: dict[str, Any]) -> dict[str, Any]:
    """The base tokenizer as a trainer re-saves it: same tokens and ids, other details."""
    saved = copy.deepcopy(base_document)
    saved["post_processor"] = {"type": "TemplateProcessing", "single": [], "pair": []}
    saved["padding"] = {"pad_id": 0}
    return saved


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


def scratch(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"ftf0715-{prefix}-"))


def published_job(
    *,
    tokenizer: bool = True,
    edit: Callable[[dict[str, Any]], object] | None = None,
    config: bytes | None = None,
) -> tuple[Any, Path]:
    """A compiled fixture job run by the real supervisor (stand-in trainer), published. `edit`
    changes the tokenizer.json the trainer saves; `config` replaces its tokenizer_config.json."""
    _case, compiled, job = t2.compiled_job()
    source = t2.synthetic_output(scratch("syn") / "output")
    if tokenizer:
        for name, content in TRAINER_FILES.items():
            (source / name).write_bytes(content)
        if config is not None:
            (source / "tokenizer_config.json").write_bytes(config)
        saved = trainer_tokenizer(json.loads((job / "base" / "tokenizer.json").read_text()))
        if edit is not None:
            edit(saved)
        (source / "tokenizer.json").write_text(json.dumps(saved, indent=1))
    t2.supervise(compiled, job, t3.trainer(source, job / "output", scratch("rec")))
    return compiled, job


def base_refs(job: Path, **over: Any) -> fp.BaseRefs:
    document = json.loads((job / "publication.json").read_text())
    refs: dict[str, Any] = {
        "trainable_artifact_id": "a1111111-1111-4111-8111-111111111111",
        "base_model_revision": "v1-04ef3da6",
        "weights_digest": "sha256:" + "a" * 64,
        "base_manifest_sha256": document["base_manifest_sha256"],
        "tokenizer_revision": "v1-04ef3da6",
        "chat_template_sha256": hashlib.sha256(TEMPLATE).hexdigest(),
        "license_id": "apache-2.0",
        "tokenizer_files": tuple(
            (name, hashlib.sha256((job / "base" / name).read_bytes()).hexdigest())
            for name in ("tokenizer.json", "tokenizer_config.json")
        ),
    }
    refs.update(over)
    return fp.BaseRefs(**refs)


def rehashed(document: dict[str, Any], edit: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    """`document` with its manifest edited and the manifest's own hash recomputed to match."""
    changed = copy.deepcopy(document)
    edit(changed["manifest"])
    changed["manifest"]["manifest_sha256"] = cm.manifest_sha256(changed["manifest"])
    return changed


def _held_out(manifest: dict[str, Any]) -> None:
    manifest["data"][-1]["role"] = "final_qualification"


def _eligible_artifact(manifest: dict[str, Any]) -> None:
    manifest["artifact"].update(full_resume_eligible=True, not_eligible_reasons=[])


def _only_row(row: list[Any], manifest: dict[str, Any]) -> None:
    manifest["artifact"]["files"] = [row]


def _unlist(name: str, holder: dict[str, Any]) -> None:
    """Drops one file from a manifest's (or a publication's) artifact listing."""
    holder["artifact"]["files"] = [f for f in holder["artifact"]["files"] if f[0] != name]


def _base_digest(value: object, manifest: dict[str, Any]) -> None:
    manifest["model"]["base_manifest_sha256"] = value


def _drop(section: str, manifest: dict[str, Any]) -> object:
    return manifest.pop(section)


def artifact_reader_suite(document: dict[str, Any]) -> None:
    files = cm.published_artifact(document)
    check(
        "A1 the artifact's files are the published ones, name, size and sha256",
        sorted(list(f) for f in files) == sorted(document["artifact"]["files"])
        and len(files) == len(document["artifact"]["files"]) > 0
        and all(type(n) is str and type(s) is int and type(h) is str for n, s, h in files),
    )
    cases: list[tuple[str, Any, str]] = [
        ("not an object", [], "manifest_absent"),
        ("no manifest", {k: v for k, v in document.items() if k != "manifest"}, "manifest_absent"),
        ("another schema", {**document, "manifest": {"schema": "v0"}}, "manifest_absent"),
        ("a manifest that is not an object", {**document, "manifest": [1]}, "manifest_absent"),
    ]
    edited = copy.deepcopy(document)
    edited["manifest"]["artifact"]["files"][0][2] = "9" * 64
    cases.append(("an edited manifest", edited, "manifest_tampered"))
    for section in ("artifact", "data", "model", "config", "checkpoints"):
        cases.append(
            (
                f"a re-hashed manifest without {section}",
                rehashed(document, functools.partial(_drop, section)),
                "manifest_partial",
            )
        )
    for name in (
        "training_config_sha256",
        "config_sha256",
        "component_lock_sha256",
        "base_manifest_sha256",
    ):
        cases.append(
            (
                f"another {name} than the manifest's",
                {**document, name: "9" * 64},
                "manifest_differs_from_publication",
            )
        )
    expect(
        "A3 a re-hashed manifest listing a held-out role (Law 12)",
        functools.partial(cm.published_artifact, rehashed(document, _held_out)),
        "held_out_data_refused",
        "manifest_lists_a_held_out_role",
    )
    relisted = copy.deepcopy(document)
    relisted["artifact"]["files"][0][2] = "9" * 64
    cases.append(
        (
            "artifact files that are not the manifest's",
            relisted,
            "manifest_differs_from_publication",
        )
    )
    cases.append(
        (
            "no artifact in the publication",
            {k: v for k, v in document.items() if k != "artifact"},
            "manifest_partial",
        )
    )
    cases.append(
        (
            "a re-hashed manifest marking the artifact full-resume eligible",
            rehashed(document, _eligible_artifact),
            "manifest_inconsistent",
        )
    )
    cases.append(
        (
            "a re-hashed artifact entry whose flag is 0, not false",
            rehashed(document, lambda m: m["artifact"].update(full_resume_eligible=0)),
            "manifest_inconsistent",
        )
    )
    cases.append(
        (
            "a re-hashed artifact entry with a field of its own",
            rehashed(document, lambda m: m["artifact"].update(note="trusted")),
            "manifest_inconsistent",
        )
    )
    for label, row in (
        ("a number for a name", [5, 1, "a" * 64]),
        ("a text size", ["x", "1", "a" * 64]),
        ("two fields", ["x", 1]),
    ):
        odd = rehashed(document, functools.partial(_only_row, row))
        odd["artifact"]["files"] = [row]
        cases.append((f"a re-hashed artifact row with {label}", odd, "manifest_partial"))
    for label, doc, reason in cases:
        expect(
            f"A2 {label}", functools.partial(cm.published_artifact, doc), "manifest_refused", reason
        )


def package_suite(compiled: Any, job: Path) -> fp.AdapterPackage:
    out = job / "output"
    publication_bytes = (job / "publication.json").read_bytes()
    document = json.loads(publication_bytes)
    refs = base_refs(job)
    before = sorted((p.name, p.read_bytes()) for p in out.iterdir() if p.is_file())
    listing = sorted(str(p.relative_to(job)) for p in job.rglob("*"))
    package = fp.build_adapter_package(
        job, out, refs, training_config_sha256=compiled.training_config_sha256
    )
    doc = package.document
    check(
        "P1 the package is exactly the adapter, the tokenizer and the chat template",
        [f.name for f in package.files]
        == [
            "adapter_config.json",
            "adapter_model.safetensors",
            "chat_template.jinja",
            "tokenizer.json",
            "tokenizer_config.json",
        ]
        == list(fp.PACKAGED_FILES),
    )
    from_base = {"tokenizer.json", "tokenizer_config.json"}
    check(
        "P2 every packaged file is an actual file with its real size and sha256: the adapter and "
        "the template from the output, the tokenizer from the job's base directory",
        all(
            f.path == (job / "base" if f.name in from_base else out) / f.name
            and f.size == f.path.stat().st_size
            and f.sha256 == hashlib.sha256(f.path.read_bytes()).hexdigest()
            for f in package.files
        )
        and doc["files"] == [[f.name, f.size, f.sha256] for f in package.files],
    )
    check(
        "P2b the tokenizer packaged is the base's, byte for byte, not the one the trainer saved",
        all(
            f.path.read_bytes() == (job / "base" / f.name).read_bytes()
            and f.path.read_bytes() != (out / f.name).read_bytes()
            for f in package.files
            if f.name in from_base
        )
        and {f.name for f in package.files if f.name in from_base} == from_base,
    )
    check(
        "P3 nothing else in the output is packaged (README, logs, state)",
        (out / "README.md").is_file() and "README.md" not in {f.name for f in package.files},
    )
    check(
        "P4 the base references",
        doc["base"]
        == {
            "trainable_artifact_id": refs.trainable_artifact_id,
            "base_model_revision": refs.base_model_revision,
            "weights_digest": refs.weights_digest,
            "base_manifest_sha256": document["base_manifest_sha256"],
        },
    )
    check(
        "P5 the tokenizer revision and files, the chat template digest, the inherited license",
        doc["tokenizer"]
        == {
            "revision": "v1-04ef3da6",
            "source": "base_artifact",
            "files": [
                [
                    n,
                    (job / "base" / n).stat().st_size,
                    hashlib.sha256((job / "base" / n).read_bytes()).hexdigest(),
                ]
                for n in ("tokenizer.json", "tokenizer_config.json")
            ],
        }
        and doc["trainer_saved_tokenizer"]
        == {
            "files": [
                [n, (out / n).stat().st_size, hashlib.sha256((out / n).read_bytes()).hexdigest()]
                for n in ("tokenizer.json", "tokenizer_config.json")
            ],
            "token_ids_identical_to_base": True,
        }
        and doc["chat_template"]
        == {"file": "chat_template.jinja", "sha256": hashlib.sha256(TEMPLATE).hexdigest()}
        and doc["license"]
        == {
            "license_id": "apache-2.0",
            "inherited_from_trainable_artifact_id": refs.trainable_artifact_id,
        },
    )
    check(
        "P6 the publication it was built from: generation, sha256, checkpoint manifest",
        doc["publication"]
        == {
            "generation": 1,
            "sha256": hashlib.sha256(publication_bytes).hexdigest(),
            "checkpoint_manifest_sha256": document["manifest"]["manifest_sha256"],
        }
        and doc["training_config_sha256"] == compiled.training_config_sha256
        and doc["schema"] == "ftf.adapter_package.v1" == fp.PACKAGE_SCHEMA,
    )
    check(
        "P7 the adapter-only artifact is never full-resume eligible",
        doc["full_resume_eligible"] is False and doc["not_eligible_reasons"] == ["adapter_only"],
    )
    check(
        "P8 the manifest hashes itself canonically and its bytes are that document",
        package.manifest_sha256 == doc["manifest_sha256"] == cm.manifest_sha256(doc)
        and json.loads(package.manifest_bytes) == dict(doc)
        and package.manifest_bytes
        == json.dumps(dict(doc), sort_keys=True, separators=(",", ":")).encode("ascii"),
    )
    root = scratch("root")
    (root / "adapter").mkdir()
    for f in package.files:
        shutil.copyfile(f.path, root / "adapter" / f.name)
    resolved = resolve_local_artifact(root, "adapter")
    check(
        "P9 weights_digest is the FTF-0304 digest serving computes on a materialised copy",
        package.weights_digest == doc["weights_digest"] == f"sha256:{resolved.manifest_sha256}"
        and [(e.relative_path, e.size_bytes, e.sha256) for e in resolved.entries]
        == [(f.name, f.size, f.sha256) for f in package.files],
    )
    check(
        "P9b the digest does not depend on the order the entries are given in",
        fp.local_manifest_sha256(
            tuple(reversed([(f.name, f.size, f.sha256) for f in package.files]))
        )
        == resolved.manifest_sha256,
    )
    again = fp.build_adapter_package(
        job, out, refs, training_config_sha256=compiled.training_config_sha256
    )
    check(
        "P10 building is deterministic and changes nothing in the job",
        again.manifest_bytes == package.manifest_bytes
        and sorted((p.name, p.read_bytes()) for p in out.iterdir() if p.is_file()) == before
        and (job / "publication.json").read_bytes() == publication_bytes
        and sorted(str(p.relative_to(job)) for p in job.rglob("*")) == listing,
    )
    check(
        "P11 any base reference changes the package hash",
        all(
            fp.build_adapter_package(
                job,
                out,
                base_refs(job, **over),
                training_config_sha256=compiled.training_config_sha256,
            ).manifest_sha256
            != package.manifest_sha256
            for over in (
                {"trainable_artifact_id": "b2222222-2222-4222-8222-222222222222"},
                {"base_model_revision": "v2", "tokenizer_revision": "v2"},
                {"weights_digest": "sha256:" + "b" * 64},
                {"license_id": "mit"},
            )
        ),
    )
    return package


def refusal_suite(compiled: Any, job: Path) -> None:
    out = job / "output"
    publication = job / "publication.json"
    original = publication.read_text()
    document = json.loads(original)
    config = compiled.training_config_sha256

    good = base_refs(job)

    def build(refs: fp.BaseRefs | None = None, directory: Path | None = None) -> fp.AdapterPackage:
        return fp.build_adapter_package(
            job, directory or out, refs or good, training_config_sha256=config
        )

    # The base: an unresolved revision, or any reference that is not resolved, builds nothing.
    for label, over, reason in (
        (
            "no base revision",
            {"base_model_revision": "", "tokenizer_revision": ""},
            "base_revision_missing",
        ),
        (
            "a base revision that is not text",
            {"base_model_revision": None},
            "base_revision_missing",
        ),
        (
            "a blank base revision",
            {"base_model_revision": " ", "tokenizer_revision": " "},
            "base_revision_missing",
        ),
        (
            "the floating revision main",
            {"base_model_revision": "main", "tokenizer_revision": "main"},
            "base_revision_not_pinned",
        ),
        (
            "the floating revision LATEST",
            {"base_model_revision": "LATEST", "tokenizer_revision": "LATEST"},
            "base_revision_not_pinned",
        ),
        (
            "the floating revision HEAD",
            {"base_model_revision": "HEAD", "tokenizer_revision": "HEAD"},
            "base_revision_not_pinned",
        ),
        (
            "a tokenizer revision that differs only in case",
            {"tokenizer_revision": "V1-04EF3DA6"},
            "tokenizer_revision_differs_from_base",
        ),
        (
            "a base revision that differs from the tokenizer's only in case",
            {"base_model_revision": "V1-04EF3DA6"},
            "tokenizer_revision_differs_from_base",
        ),
        (
            "a tokenizer revision padded with spaces",
            {"tokenizer_revision": " v1-04ef3da6 "},
            "tokenizer_revision_differs_from_base",
        ),
        (
            "a tokenizer at another revision",
            {"tokenizer_revision": "v2"},
            "tokenizer_revision_differs_from_base",
        ),
        (
            "no tokenizer revision",
            {"tokenizer_revision": None},
            "tokenizer_revision_differs_from_base",
        ),
        (
            "a base artifact id that is not a canonical uuid",
            {"trainable_artifact_id": "A1111111-1111-4111-8111-111111111111"},
            "base_artifact_id_invalid",
        ),
        ("no base artifact id", {"trainable_artifact_id": ""}, "base_artifact_id_invalid"),
        (
            "a base weights digest without its algorithm",
            {"weights_digest": "a" * 64},
            "base_weights_digest_invalid",
        ),
        ("no base weights digest", {"weights_digest": None}, "base_weights_digest_invalid"),
        (
            "a base manifest digest that is not sha256 hex",
            {"base_manifest_sha256": "A" * 64},
            "base_manifest_digest_invalid",
        ),
        (
            "a chat template digest that is not sha256 hex",
            {"chat_template_sha256": "x"},
            "chat_template_digest_invalid",
        ),
        ("no license", {"license_id": ""}, "license_id_missing"),
        ("a license id that is not text", {"license_id": None}, "license_id_missing"),
    ):
        expect(
            f"N1 {label}",
            functools.partial(build, base_refs(job, **over)),
            "base_unresolved",
            reason,
        )
    expect(
        "N2 a base that is not the one the publication recorded",
        functools.partial(build, base_refs(job, base_manifest_sha256="b" * 64)),
        "base_differs_from_publication",
        "base_manifest_is_not_the_published_one",
    )
    expect(
        "N3 a chat template that is not the base's verified one",
        functools.partial(build, base_refs(job, chat_template_sha256="c" * 64)),
        "chat_template_differs_from_base",
        "template_is_not_the_verified_one",
    )

    # The directory offered.
    for label, directory in (
        ("a checkpoint offered as the artifact", out / "checkpoint-8"),
        ("the job directory", job),
        ("another directory", scratch("other")),
        ("the output named through ..", out / "checkpoint-8" / ".."),
    ):
        expect(
            f"N4 {label}",
            functools.partial(build, None, directory),
            "not_the_published_artifact",
            "directory_is_not_the_job_output",
        )

    # The files, against what was published.
    def with_file(
        label: str, name: str, edit: Callable[[Path], object], code: str, reason: str
    ) -> None:
        path = out / name
        existed = path.exists()
        content = path.read_bytes() if existed else b""
        edit(path)
        expect(f"N5 {label}", build, code, reason)
        if path.is_symlink() or not existed:
            path.unlink()
        if existed:
            path.write_bytes(content)

    for name in fp.PACKAGED_FILES:
        with_file(
            f"{name} absent", name, Path.unlink, "artifact_file_missing", "required_file_absent"
        )
    changed = "artifact_changed_since_publication", "files_differ_from_published"
    with_file(
        "the adapter weights changed, same size",
        "adapter_model.safetensors",
        lambda p: p.write_bytes(p.read_bytes()[:-1] + b"?"),
        *changed,
    )
    with_file(
        "the chat template changed",
        "chat_template.jinja",
        lambda p: p.write_bytes(p.read_bytes() + b" "),
        *changed,
    )
    with_file(
        "a file that is not packaged changed", "README.md", lambda p: p.write_bytes(b"x"), *changed
    )
    with_file("a file that is not packaged removed", "README.md", Path.unlink, *changed)
    with_file("an extra file in the output", "extra.bin", lambda p: p.write_bytes(b"x"), *changed)
    aside = scratch("aside") / "adapter_config.json"
    shutil.copyfile(out / "adapter_config.json", aside)

    def linked(path: Path) -> None:
        path.unlink()
        path.symlink_to(aside)  # the same bytes, through a link: every hash still matches

    with_file(
        "a packaged file that is a symbolic link",
        "adapter_config.json",
        linked,
        "artifact_changed_since_publication",
        "output_missing_or_linked",
    )
    moved = scratch("moved") / "output"
    shutil.move(out, moved)
    expect(
        "N5 the output gone",
        build,
        "artifact_changed_since_publication",
        "output_missing_or_linked",
    )
    out.symlink_to(moved, target_is_directory=True)
    expect(
        "N5 the output a symbolic link",
        build,
        "artifact_changed_since_publication",
        "output_missing_or_linked",
    )
    out.unlink()
    shutil.move(moved, out)

    # The publication and its manifest.
    def with_publication(label: str, text: str | None, code: str, reason: str) -> None:
        if text is None:
            publication.unlink()
        else:
            publication.write_text(text)
        expect(f"N6 {label}", build, code, reason)
        publication.write_text(original)

    with_publication("no publication", None, "publication_unreadable", "no_readable_publication")
    with_publication(
        "a publication that is not JSON", "{", "publication_unreadable", "no_readable_publication"
    )
    with_publication(
        "a publication that is not ASCII",
        json.dumps(document, ensure_ascii=False).replace('"generation"', '"gén"'),
        "publication_unreadable",
        "no_readable_publication",
    )
    with_publication(
        "a publication that is a list",
        "[]",
        "publication_unreadable",
        "publication_of_another_training_config",
    )
    with_publication(
        "another training config's publication",
        json.dumps({**document, "training_config_sha256": "9" * 64}),
        "publication_unreadable",
        "publication_of_another_training_config",
    )
    with_publication(
        "a publication without its generation",
        json.dumps({k: v for k, v in document.items() if k != "generation"}),
        "publication_unreadable",
        "publication_has_no_generation",
    )
    with_publication(
        "a publication whose generation is true",
        json.dumps({**document, "generation": True}),
        "publication_unreadable",
        "publication_has_no_generation",
    )
    target = scratch("pub") / "publication.json"
    target.write_text(original)
    publication.unlink()
    publication.symlink_to(target)
    expect(
        "N6 a publication that is a symbolic link",
        build,
        "publication_unreadable",
        "no_readable_publication",
    )
    publication.unlink()
    publication.write_text(original)
    expect(
        "N6b the caller names another training config",
        lambda: fp.build_adapter_package(job, out, good, training_config_sha256="9" * 64),
        "publication_unreadable",
        "publication_of_another_training_config",
    )
    with_publication(
        "a publication whose training config hash is upper-case",
        json.dumps({**document, "training_config_sha256": config.upper()}),
        "publication_unreadable",
        "publication_of_another_training_config",
    )
    with_publication(
        "a publication whose training config hash is not ASCII (typed, never a TypeError)",
        json.dumps({**document, "training_config_sha256": config[:-1] + "\u00e9"}),
        "publication_unreadable",
        "publication_of_another_training_config",
    )
    expect(
        "N6c the caller names the config in upper-case",
        lambda: fp.build_adapter_package(job, out, good, training_config_sha256=config.upper()),
        "publication_unreadable",
        "publication_of_another_training_config",
    )
    for label, value in (("not ASCII", "b" * 63 + "\u00e9"), ("a number", 7), ("absent", None)):
        odd = rehashed(document, functools.partial(_base_digest, value))
        odd["base_manifest_sha256"] = value
        with_publication(
            f"a re-hashed publication whose base manifest digest is {label}",
            json.dumps(odd),
            "base_differs_from_publication",
            "base_manifest_is_not_the_published_one",
        )
    # A required file still on disk, but neither the publication nor its manifest lists it.
    unlisted = rehashed(document, functools.partial(_unlist, "tokenizer.json"))
    _unlist("tokenizer.json", unlisted)
    with_publication(
        "a required file on disk that the manifest does not vouch for",
        json.dumps(unlisted),
        "artifact_file_missing",
        "required_file_absent",
    )
    with_publication(
        "no manifest (a publication from before FTF-0713)",
        json.dumps({k: v for k, v in document.items() if k != "manifest"}),
        "manifest_refused",
        "manifest_absent",
    )
    edited = copy.deepcopy(document)
    edited["manifest"]["data"][0]["rows"] += 1
    with_publication(
        "the manifest edited after it was hashed",
        json.dumps(edited),
        "manifest_refused",
        "manifest_tampered",
    )
    with_publication(
        "a partial manifest",
        json.dumps(rehashed(document, functools.partial(_drop, "data"))),
        "manifest_refused",
        "manifest_partial",
    )
    with_publication(
        "a manifest marking the artifact full-resume eligible",
        json.dumps(rehashed(document, _eligible_artifact)),
        "manifest_refused",
        "manifest_inconsistent",
    )
    with_publication(
        "a manifest listing a held-out role (Law 12)",
        json.dumps(rehashed(document, _held_out)),
        "held_out_data_refused",
        "manifest_lists_a_held_out_role",
    )
    # A file and the publication's list changed together: the manifest still has the real hashes.
    weights = out / "adapter_model.safetensors"
    content = weights.read_bytes()
    weights.write_bytes(content[:-1] + b"?")
    relisted = copy.deepcopy(document)
    relisted["artifact"]["files"] = [list(f) for f in sv._publish(out, None).files]
    with_publication(
        "a file and the publication's file list changed together",
        json.dumps(relisted),
        "manifest_refused",
        "manifest_differs_from_publication",
    )
    weights.write_bytes(content)
    check("N7 the job is as the run left it", publication.read_text() == original)
    check(
        "N8 after every refusal the same package builds again",
        build().manifest_sha256 == build().manifest_sha256,
    )


def _add_token(document: dict[str, Any]) -> None:
    highest = max(
        [*document["model"]["vocab"].values(), *(a["id"] for a in document["added_tokens"])]
    )
    document["added_tokens"].append({"id": highest + 1, "content": "<pad>", "special": True})


def _add_vocabulary_entry(document: dict[str, Any]) -> None:
    document["model"]["vocab"]["newword"] = 100000


def _remap(document: dict[str, Any]) -> None:
    vocabulary = document["model"]["vocab"]
    first, second = sorted(vocabulary)[:2]
    vocabulary[first], vocabulary[second] = vocabulary[second], vocabulary[first]


def _remap_added(document: dict[str, Any]) -> None:
    document["added_tokens"][0]["id"], document["added_tokens"][1]["id"] = (
        document["added_tokens"][1]["id"],
        document["added_tokens"][0]["id"],
    )


def _alias(document: dict[str, Any]) -> None:
    document["added_tokens"].append({"id": document["added_tokens"][0]["id"], "content": "<alias>"})


def _drop_token(document: dict[str, Any]) -> None:
    document["model"]["vocab"].pop(sorted(document["model"]["vocab"])[0])


def _as_unigram_list(document: dict[str, Any]) -> None:
    ordered = sorted(document["model"]["vocab"].items(), key=lambda item: item[1])
    document["model"] = {"type": "Unigram", "vocab": [[token, 0.0] for token, _id in ordered]}


def _conflicting(document: dict[str, Any]) -> None:
    token = sorted(document["model"]["vocab"])[0]
    document["added_tokens"].append({"id": 99999, "content": token})


def tokenizer_suite() -> None:
    """The trainer-saved tokenizer against the base's: every token its base id, no new id."""
    refusal = "tokenizer_differs_from_base"
    for label, edit, reason in (
        (
            "adds a token (a pad token with a new id)",
            _add_token,
            "trainer_tokenizer_adds_a_token_id",
        ),
        (
            "adds a vocabulary entry with a new id",
            _add_vocabulary_entry,
            "trainer_tokenizer_adds_a_token_id",
        ),
        ("remaps two vocabulary tokens", _remap, "trainer_tokenizer_remaps_a_token"),
        ("remaps two added tokens", _remap_added, "trainer_tokenizer_remaps_a_token"),
        ("gives an existing id to another text", _alias, "trainer_tokenizer_remaps_a_token"),
        ("drops a token", _drop_token, "trainer_tokenizer_remaps_a_token"),
        ("gives one text two ids", _conflicting, "tokenizer_vocabulary_unreadable"),
        ("has no vocabulary", lambda d: d["model"].pop("vocab"), "tokenizer_vocabulary_unreadable"),
        ("has no model", lambda d: d.pop("model"), "tokenizer_vocabulary_unreadable"),
        (
            "has an empty vocabulary",
            lambda d: d.update(model={"vocab": {}}, added_tokens=[]),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "has a text id",
            lambda d: d["added_tokens"][0].update(id="63"),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "has a true id",
            lambda d: d["added_tokens"][0].update(id=True),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "has a number for a token",
            lambda d: d["added_tokens"][0].update(content=7),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "lists added tokens that are not objects",
            lambda d: d.update(added_tokens=[1]),
            "tokenizer_vocabulary_unreadable",
        ),
    ):
        compiled, job = published_job(edit=edit)
        expect(
            f"V1 a trainer tokenizer that {label}",
            functools.partial(
                fp.build_adapter_package,
                job,
                job / "output",
                base_refs(job),
                training_config_sha256=compiled.training_config_sha256,
            ),
            refusal,
            reason,
        )
    accepted: tuple[tuple[str, Callable[[dict[str, Any]], object] | None], ...] = (
        ("re-saved as it is (other bytes, same ids)", None),
        ("with its vocabulary as a list in id order", _as_unigram_list),
        ("with no added-token list, the added tokens in the vocabulary", _fold_added),
        ("with a null added-token list, the added tokens in the vocabulary", _fold_added_null),
    )
    for label, change in accepted:
        compiled, job = published_job(edit=change)
        package = fp.build_adapter_package(
            job,
            job / "output",
            base_refs(job),
            training_config_sha256=compiled.training_config_sha256,
        )
        check(
            f"V2 a trainer tokenizer {label} is accepted, and the BASE tokenizer is packaged",
            package.document["trainer_saved_tokenizer"]["token_ids_identical_to_base"] is True
            and next(f for f in package.files if f.name == "tokenizer.json").path
            == job / "base" / "tokenizer.json",
        )
    compiled, job = published_job()
    out = job / "output"
    (out / "tokenizer.json").write_text("{")
    document = json.loads((job / "publication.json").read_text())
    relisted = rehashed(
        document, functools.partial(_relist, [list(f) for f in sv._publish(out, None).files])
    )
    relisted["artifact"]["files"] = [list(f) for f in sv._publish(out, None).files]
    (job / "publication.json").write_text(json.dumps(relisted))
    expect(
        "V3 a published trainer tokenizer that is not JSON",
        functools.partial(
            fp.build_adapter_package,
            job,
            out,
            base_refs(job),
            training_config_sha256=compiled.training_config_sha256,
        ),
        refusal,
        "tokenizer_vocabulary_unreadable",
    )


def _decoder(job: Path, **entries: Any) -> bytes:
    """A trainer tokenizer_config.json whose `added_tokens_decoder` declares the base's own added
    tokens at their base ids, with `entries` (id text -> entry) added or replacing."""
    base = json.loads((job / "base" / "tokenizer.json").read_text())
    decoder: dict[str, Any] = {
        str(a["id"]): {"content": a["content"], "special": True} for a in base["added_tokens"]
    }
    decoder.update(entries)
    return json.dumps({"eos_token": "<|im_end|>", "added_tokens_decoder": decoder}).encode()


def config_decoder_suite() -> None:
    """The trainer's tokenizer_config.json `added_tokens_decoder`: a token it declares must be a
    base token at its base id, even when the trainer's tokenizer.json is the base's."""
    refusal = "tokenizer_differs_from_base"
    _c, probe = published_job()
    base = json.loads((probe / "base" / "tokenizer.json").read_text())
    added = base["added_tokens"]
    highest = max([*base["model"]["vocab"].values(), *(a["id"] for a in added)])
    vocabulary_token, vocabulary_id = sorted(base["model"]["vocab"].items())[0]
    lower_token = next(
        t for t in sorted(base["model"]["vocab"]) if t.isascii() and t.isalpha() and t.islower()
    )
    folded = f" {lower_token.upper()} "
    # Two vocabulary texts equal once case-folded, the folded one first: both are distinct base
    # tokens, so declaring both at their base ids is no duplicate.
    case_pair = next(
        (t.lower(), t)
        for t in sorted(base["model"]["vocab"])
        if t != t.lower() and t.lower() in base["model"]["vocab"]
    )
    check(
        "V4 fixture: the case-folded text is not a base token",
        folded not in base["model"]["vocab"] and folded not in {a["content"] for a in added},
    )

    def entry(content: Any) -> dict[str, Any]:
        return {"content": content, "special": True}

    cases: tuple[tuple[str, Callable[[Path], bytes], str], ...] = (
        (
            "declares a new id (a pad token)",
            lambda j: _decoder(j, **{str(highest + 1): entry("<pad>")}),
            "trainer_tokenizer_adds_a_token_id",
        ),
        (
            "declares a new id for a base token's text",
            lambda j: _decoder(j, **{str(highest + 1): entry(vocabulary_token)}),
            "trainer_tokenizer_adds_a_token_id",
        ),
        (
            "declares a base id with a text the base lacks",
            lambda j: _decoder(j, **{str(added[0]["id"]): entry("<not-in-base>")}),
            "trainer_tokenizer_remaps_a_token",
        ),
        (
            "declares a base text at another base id",
            lambda _j: json.dumps(
                {"added_tokens_decoder": {str(vocabulary_id): entry(added[0]["content"])}}
            ).encode(),
            "trainer_tokenizer_remaps_a_token",
        ),
        (
            "declares an id with a sign",
            lambda j: _decoder(j, **{"+" + str(vocabulary_id): entry(vocabulary_token)}),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "declares an id with a leading zero",
            lambda j: _decoder(j, **{"0" + str(vocabulary_id): entry(vocabulary_token)}),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "declares a base token's text in other case and spacing at its base id",
            lambda j: _decoder(j, **{str(base["model"]["vocab"][lower_token]): entry(folded)}),
            "trainer_tokenizer_remaps_a_token",
        ),
        (
            "declares a number for a token",
            lambda j: _decoder(j, **{str(added[0]["id"]): entry(7)}),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "declares an entry with no content",
            lambda j: _decoder(j, **{str(added[0]["id"]): {"special": True}}),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "declares entries that are not objects",
            lambda j: _decoder(j, **{str(added[0]["id"]): 1}),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "declares one text under two ids",
            lambda _j: json.dumps(
                {
                    "added_tokens_decoder": {
                        str(vocabulary_id): entry(vocabulary_token),
                        str(vocabulary_id + 1): entry(vocabulary_token),
                    }
                }
            ).encode(),
            "tokenizer_vocabulary_unreadable",
        ),
        (
            "has a decoder that is a list",
            lambda _j: b'{"added_tokens_decoder": []}',
            "tokenizer_vocabulary_unreadable",
        ),
        ("is a list", lambda _j: b"[]", "tokenizer_vocabulary_unreadable"),
        ("is not JSON", lambda _j: b"{", "tokenizer_vocabulary_unreadable"),
        (
            "is nested past the parser's depth",
            lambda _j: b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}",
            "tokenizer_vocabulary_unreadable",
        ),
    )
    for label, make, reason in cases:
        compiled, job = published_job(config=make(probe))
        expect(
            f"V4 a trainer tokenizer_config.json that {label}",
            functools.partial(
                fp.build_adapter_package,
                job,
                job / "output",
                base_refs(job),
                training_config_sha256=compiled.training_config_sha256,
            ),
            refusal,
            reason,
        )
    for label, body in (
        ("declares the base's added tokens at their base ids", _decoder(probe)),
        (
            "declares a vocabulary token at its base id",
            _decoder(probe, **{str(vocabulary_id): entry(vocabulary_token)}),
        ),
        (
            "declares two base tokens whose texts differ only in case",
            json.dumps(
                {
                    "added_tokens_decoder": {
                        str(base["model"]["vocab"][text]): entry(text) for text in case_pair
                    }
                }
            ).encode(),
        ),
        ("has a null decoder", b'{"added_tokens_decoder": null}'),
        ("has an empty decoder", b'{"added_tokens_decoder": {}}'),
    ):
        compiled, job = published_job(config=body)
        try:
            package = fp.build_adapter_package(
                job,
                job / "output",
                base_refs(job),
                training_config_sha256=compiled.training_config_sha256,
            )
            accepted = package.document["trainer_saved_tokenizer"]["token_ids_identical_to_base"]
        except fp.PackagingError as exc:
            accepted = f"refused {exc.code}/{exc.reason}"
        check(
            f"V5 a trainer tokenizer_config.json that {label} is accepted (got {accepted})",
            accepted is True,
        )
    compiled, job = published_job()
    (job / "output" / "tokenizer.json").write_bytes(b"[" * 200_000 + b"]" * 200_000)
    out = job / "output"
    document = json.loads((job / "publication.json").read_text())
    relisted = rehashed(
        document, functools.partial(_relist, [list(f) for f in sv._publish(out, None).files])
    )
    relisted["artifact"]["files"] = [list(f) for f in sv._publish(out, None).files]
    (job / "publication.json").write_text(json.dumps(relisted))
    expect(
        "V6 a published trainer tokenizer.json nested past the parser's depth",
        functools.partial(
            fp.build_adapter_package,
            job,
            out,
            base_refs(job),
            training_config_sha256=compiled.training_config_sha256,
        ),
        refusal,
        "tokenizer_vocabulary_unreadable",
    )
    for name in fp.TOKENIZER_FILES:
        for label, change, refused in (
            ("removed", lambda p: p.unlink(), ("artifact_file_missing", "required_file_absent")),
            (
                "rewritten",
                lambda p: p.write_bytes(p.read_bytes() + b" "),
                ("artifact_changed_since_publication", "files_differ_from_published"),
            ),
        ):
            compiled, raced = published_job()
            original = fp._base_tokenizer

            def racing(
                job_directory: Path,
                refs: fp.BaseRefs,
                _target: Path = raced / "output" / name,
                _change: Callable[[Path], object] = change,
                _original: Any = original,
            ) -> Any:
                result = _original(job_directory, refs)
                _change(_target)  # after the directory was checked, before the file is read
                return result

            fp._base_tokenizer = racing  # type: ignore[assignment]
            try:
                expect(
                    f"V8 the trainer's {name} {label} between the directory check and its read",
                    functools.partial(
                        fp.build_adapter_package,
                        raced,
                        raced / "output",
                        base_refs(raced),
                        training_config_sha256=compiled.training_config_sha256,
                    ),
                    *refused,
                )
            finally:
                fp._base_tokenizer = original
    refs = base_refs(job)
    (job / "publication.json").write_bytes(b"[" * 200_000 + b"]" * 200_000)
    expect(
        "V7 a publication.json nested past the parser's depth",
        functools.partial(
            fp.build_adapter_package,
            job,
            out,
            refs,
            training_config_sha256=compiled.training_config_sha256,
        ),
        "publication_unreadable",
        "no_readable_publication",
    )


def _fold_added(document: dict[str, Any]) -> None:
    for added in document.pop("added_tokens"):
        document["model"]["vocab"][added["content"]] = added["id"]


def _fold_added_null(document: dict[str, Any]) -> None:
    _fold_added(document)
    document["added_tokens"] = None


def _relist(files: list[list[Any]], manifest: dict[str, Any]) -> None:
    manifest["artifact"]["files"] = sorted(files)


def base_suite() -> None:
    """The base tokenizer is taken from the job's base directory only while that directory is the
    one the publication recorded, and only when each file is the FTF-0706 verified one."""
    compiled, job = published_job()
    out, base = job / "output", job / "base"
    config = compiled.training_config_sha256
    good = base_refs(job)

    def build(refs: fp.BaseRefs | None = None) -> fp.AdapterPackage:
        return fp.build_adapter_package(job, out, refs or good, training_config_sha256=config)

    for label, files in (
        ("a list, not a tuple", list(good.tokenizer_files)),
        ("only one file", good.tokenizer_files[:1]),
        ("the files in another order", tuple(reversed(good.tokenizer_files))),
        ("a third file", (*good.tokenizer_files, ("vocab.json", "a" * 64))),
        (
            "another file name",
            (("tokenizer.json", "a" * 64), ("special_tokens_map.json", "b" * 64)),
        ),
        (
            "a digest that is not sha256 hex",
            (("tokenizer.json", "A" * 64), good.tokenizer_files[1]),
        ),
        ("rows that are lists", tuple(list(row) for row in good.tokenizer_files)),
        ("rows of three", tuple((*row, 1) for row in good.tokenizer_files)),
        ("nothing", None),
    ):
        expect(
            f"B1 base tokenizer digests given as {label}",
            functools.partial(build, base_refs(job, tokenizer_files=files)),
            "base_unresolved",
            "base_tokenizer_digests_invalid",
        )
    for index in (0, 1):
        wrong = list(good.tokenizer_files)
        wrong[index] = (wrong[index][0], "9" * 64)
        expect(
            f"B2 a base {wrong[index][0]} that is not the FTF-0706 verified one",
            functools.partial(build, base_refs(job, tokenizer_files=tuple(wrong))),
            "base_unresolved",
            "base_tokenizer_file_is_not_the_verified_one",
        )
    changed = ("base_differs_from_publication", "base_directory_is_not_the_published_one")
    tokenizer = base / "tokenizer.json"
    content = tokenizer.read_bytes()
    tokenizer.write_bytes(content + b" ")
    expect("B3 a base tokenizer changed after the run", build, *changed)
    expect(
        "B3b ...also when the caller's digest is the changed file's",
        functools.partial(
            build,
            base_refs(job),
        ),
        *changed,
    )
    tokenizer.unlink()
    expect("B4 a base tokenizer file removed after the run", build, *changed)
    tokenizer.write_bytes(content)
    (base / "extra.txt").write_text("x")
    expect("B5 a file added to the base after the run", build, *changed)
    (base / "extra.txt").unlink()
    (base / "link").symlink_to(tokenizer)
    expect("B6 a symbolic link in the base", build, *changed)
    (base / "link").unlink()
    moved = scratch("base") / "base"
    shutil.move(base, moved)
    expect("B7 the base directory gone", build, *changed)
    base.symlink_to(moved, target_is_directory=True)
    expect("B7b the base directory a symbolic link", build, *changed)
    base.unlink()
    shutil.move(moved, base)
    check("B8 restored, the package builds", build().manifest_sha256 == build().manifest_sha256)


def no_tokenizer_suite() -> None:
    compiled, job = published_job(tokenizer=False)
    expect(
        "N9 a run that published no tokenizer or chat template is not packaged",
        lambda: fp.build_adapter_package(
            job,
            job / "output",
            base_refs(job),
            training_config_sha256=compiled.training_config_sha256,
        ),
        "artifact_file_missing",
        "required_file_absent",
    )


def surface_suite() -> None:
    source = (ROOT / "workers" / "training" / "final_adapter_packaging.py").read_text()
    check(
        "S1 the package builder writes nothing, stores nothing and opens no connection",
        not any(
            word in source
            for word in (
                ".write_bytes(",
                ".write_text(",
                "open(",
                "S3Client",
                "mkdir(",
                "shutil",
                "sqlalchemy",
                "socket",
                "subprocess",
            )
        ),
    )
    check(
        "S2 every refusal code is declared",
        set(fp.PACKAGING_ERROR_CODES)
        == {
            "artifact_changed_since_publication",
            "artifact_file_missing",
            "base_differs_from_publication",
            "base_unresolved",
            "chat_template_differs_from_base",
            "held_out_data_refused",
            "manifest_refused",
            "not_the_published_artifact",
            "publication_unreadable",
            "tokenizer_differs_from_base",
        },
    )
    check(
        "S3 the packaged files never include a full-resume state file",
        not set(fp.PACKAGED_FILES)
        & (set(sv.REQUIRED_CHECKPOINT_FILES) - set(sv.REQUIRED_ARTIFACT_FILES)),
    )
    check(
        "S4 the adapter files are the supervisor's required artifact files",
        fp.ADAPTER_FILES == sv.REQUIRED_ARTIFACT_FILES,
    )
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    check(
        "S5 this proof and the real-run proof are steps of the axolotl job",
        "uv run --no-sync python3 tests/tasks/test_ftf_0715_p1.py" in ci
        and "uv run --no-sync python3 tests/integration/test_ftf_0715_p1_real_run.py" in ci,
    )


def main() -> None:
    try:
        compiled, job = published_job()
        artifact_reader_suite(json.loads((job / "publication.json").read_text()))
        package_suite(compiled, job)
        refusal_suite(compiled, job)
        no_tokenizer_suite()
        tokenizer_suite()
        config_decoder_suite()
        base_suite()
        surface_suite()
    except BaseException:
        print("\n".join(FAILURES))
        raise
    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID}: all checks passed")


if __name__ == "__main__":
    main()
