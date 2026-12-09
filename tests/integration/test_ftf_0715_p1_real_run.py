#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0715-P1 on a real CPU training run: the adapter package of a real publication.

Run: `uv run --no-sync python3 tests/integration/test_ftf_0715_p1_real_run.py` (needs the
`axolotl` extra). A real FTF-0706 prepared job is compiled, trained on CPU by the pinned Axolotl
under the real supervisor and published; `build_adapter_package` then packages what the
publication's manifest vouches for, with the base facts the prepared job verified.

- the package is the real adapter (a LoRA safetensors of the configured rank), the tokenizer the
  run saved and the chat template, whose sha256 is the base's verified template digest;
- a copy materialised into a directory is given the same digest by the serving-side resolver
  (`app.artifacts.local_artifact_resolver`), carries no code and no pickle weights, and its
  tokenizer and adapter load;
- the trainer's log and the full-resume state are not in it;
- on the same real job: a floating base revision, an absent tokenizer file, and a run killed
  after its last checkpoint (no final adapter) build no package.

The supervisor entry point is used directly; `training-job run` on the real store launching a
trainer is FTF-R003-P5b, and the run through that command is FTF-0715-P3.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p3_real_run", ROOT / "tests" / "integration" / "test_ftf_r003_p3_real_run.py"
)
assert _spec is not None and _spec.loader is not None
rr: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p3_real_run"] = rr
_spec.loader.exec_module(rr)  # helpers only; its suites do not run

from workers.training import final_adapter_packaging as fp  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

from app.artifacts.local_artifact_resolver import resolve_local_artifact  # noqa: E402

FAILURES: list[str] = []
CID = "FTF-0715-P1"
LICENSE_ID = "apache-2.0"  # the id carried by the base artifact's row; a reference, not a text


def check(description: str, condition: bool) -> None:
    print(("ok   " if condition else "FAIL ") + description)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def expect(label: str, action: Any, code: str, reason: str) -> None:
    try:
        action()
    except fp.PackagingError as exc:
        check(
            f"{label}: {code}/{reason} (got {exc.code}/{exc.reason})",
            (exc.code, exc.reason) == (code, reason),
        )
        return
    check(f"{label}: {code}/{reason} (got no refusal)", False)


def main() -> None:
    _case, prepared, compiled = rr.compiled_job()
    job = prepared.job_directory
    receipt = rr.supervise(compiled, job)
    out = job / "output"
    base = prepared.base
    refs = fp.BaseRefs(
        trainable_artifact_id=base.artifact_id,
        base_model_revision=base.base_revision,
        weights_digest=base.weights_digest,
        base_manifest_sha256=sv.base_manifest_sha256(base.directory),
        tokenizer_revision=base.base_revision,
        chat_template_sha256=base.tokenizer_config.chat_template_sha256,
        license_id=LICENSE_ID,
        # the FTF-0706 digests of the base artifact's verified tokenizer files
        tokenizer_files=tuple(
            (item.path, item.sha256)
            for item in sorted(base.files, key=lambda f: f.path)
            if item.path in fp.TOKENIZER_FILES
        ),
    )
    check(
        "R0 a real CPU run was published with its manifest",
        receipt.status == "completed"
        and receipt.global_step > 0
        and len(receipt.manifest_sha256) == 64,
    )

    def build(over: fp.BaseRefs | None = None) -> fp.AdapterPackage:
        return fp.build_adapter_package(
            job, out, over or refs, training_config_sha256=compiled.training_config_sha256
        )

    package = build()
    names = [f.name for f in package.files]
    check(
        f"R1 the package is the adapter, tokenizer and chat template ({names})",
        names == list(fp.PACKAGED_FILES),
    )
    check(
        "R2 every packaged file is the real output file, re-hashed",
        all(
            f.sha256 == hashlib.sha256(f.path.read_bytes()).hexdigest() and f.size > 0
            for f in package.files
        ),
    )
    template = next(f for f in package.files if f.name == fp.CHAT_TEMPLATE_FILE)
    check(
        "R3 the packaged chat template is the base's verified template",
        template.sha256
        == base.tokenizer_config.chat_template_sha256
        == package.document["chat_template"]["sha256"],
    )
    tokenizers = [f for f in package.files if f.name in fp.TOKENIZER_FILES]
    check(
        "R3b the tokenizer packaged is the base artifact's verified one (its FTF-0706 digests), "
        "read from the job's base directory",
        [(f.name, f.sha256) for f in tokenizers] == list(refs.tokenizer_files)
        and len(tokenizers) == 2
        and all(f.path == base.directory / f.name for f in tokenizers)
        and package.document["tokenizer"]["source"] == "base_artifact"
        and package.document["tokenizer"]["revision"] == base.base_revision,
    )
    saved = {n: hashlib.sha256((out / n).read_bytes()).hexdigest() for n in fp.TOKENIZER_FILES}
    differing = sorted(n for n, sha in saved.items() if sha != dict(refs.tokenizer_files)[n])
    check(
        f"R3c the real trainer saved its own tokenizer files (differing from the base's: "
        f"{differing}); recorded as an observation with the same token ids, not packaged",
        len(differing) > 0
        and [(n, sha) for n, _size, sha in package.document["trainer_saved_tokenizer"]["files"]]
        == sorted(saved.items())
        and package.document["trainer_saved_tokenizer"]["token_ids_identical_to_base"] is True,
    )
    published = {name for name, _size, _sha in receipt.artifact.files}
    check(
        f"R4 the trainer's log and README are published, not packaged ({sorted(published)})",
        {"debug.log", "README.md"} <= published and not {"debug.log", "README.md"} & set(names),
    )
    check(
        "R5 the package records the run's publication and base, never full-resume eligible",
        package.document["publication"]["sha256"] == receipt.publication_sha256
        and package.document["publication"]["checkpoint_manifest_sha256"] == receipt.manifest_sha256
        and package.document["base"]["base_manifest_sha256"] == receipt.base_manifest_sha256
        and package.document["base"]["weights_digest"] == base.weights_digest
        and package.document["full_resume_eligible"] is False,
    )

    root = Path(tempfile.mkdtemp(prefix="ftf0715-real-root-"))
    (root / "adapter").mkdir()
    for f in package.files:
        shutil.copyfile(f.path, root / "adapter" / f.name)
    resolved = resolve_local_artifact(root, "adapter")
    check(
        "R6 the serving-side resolver gives a materialised copy the package's weights_digest",
        package.weights_digest == f"sha256:{resolved.manifest_sha256}",
    )
    check(
        "R7 the materialised copy carries no code and no pickle weights",
        not any(
            e.relative_path.lower().endswith((".py", ".bin", ".pt", ".pth", ".pkl", ".pickle"))
            for e in resolved.entries
        ),
    )
    from safetensors.torch import load_file
    from tokenizers import Tokenizer

    tensors = load_file(root / "adapter" / "adapter_model.safetensors")
    rank = json.loads((root / "adapter" / "adapter_config.json").read_text())["r"]
    check(
        f"R8 the packaged adapter loads: LoRA factors of rank {rank}",
        len(tensors) > 0
        and all(".lora_A." in k or ".lora_B." in k for k in tensors)
        and all(rank in tuple(v.shape) for v in tensors.values()),
    )
    tokenizer = Tokenizer.from_file(str(root / "adapter" / "tokenizer.json"))
    check("R9 the packaged tokenizer loads", tokenizer.get_vocab_size() > 0)

    expect(
        "R10 a floating base revision builds no package",
        lambda: build(
            fp.BaseRefs(
                **{**refs.__dict__, "base_model_revision": "main", "tokenizer_revision": "main"}
            )
        ),
        "base_unresolved",
        "base_revision_not_pinned",
    )
    tokenizer_file = out / "tokenizer.json"
    content = tokenizer_file.read_bytes()
    tokenizer_file.unlink()
    expect(
        "R11 an absent tokenizer file builds no package",
        build,
        "artifact_file_missing",
        "required_file_absent",
    )
    tokenizer_file.write_bytes(content)
    check(
        "R12 restored, the same package builds", build().manifest_sha256 == package.manifest_sha256
    )
    rr._kill_after_checkpoint_4(out)
    expect(
        "R13 a run killed after its checkpoint (no final adapter) builds no package",
        build,
        "artifact_file_missing",
        "required_file_absent",
    )

    if FAILURES:
        print("\n".join(FAILURES))
        sys.exit(1)
    print(f"{CID} real run: all checks passed")


if __name__ == "__main__":
    main()
