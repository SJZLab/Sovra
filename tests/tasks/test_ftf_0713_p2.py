#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-0713-P2: the receipt `python -m workers.training training-job run` prints carries the
publication's checkpoint hash manifest sha256 and the base model directory's manifest sha256.

Through the worker's real entry point (`workers.training.__main__.main`) with FTF-R003-P4's CPU
stand-in trainer (the real Axolotl run on the real stores is
tests/integration/test_ftf_0713_p2_run.py):

  - R1 a first run: COMPLETED; the printed receipt's `manifest_sha256` is the sha256 the
    publication's `manifest` records for itself and the one `checkpoint_manifest.manifest_sha256`
    computes from its content; `base_manifest_sha256` is the base manifest the compile recorded,
    the one the manifest's model section names; the two differ from each other and from the
    publication's and the artifact's own hashes (a swapped field is red);
  - R2 a resume after a kill right after checkpoint 4: COMPLETED from step 4, generation 2, and
    the new receipt carries the NEW publication's manifest hash and the same base hash;
  - R3 a complete publication run again: ALREADY_PUBLISHED, whose receipt names only the
    generation (no hash it did not compute).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p4_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p4.py"
)
assert _spec is not None and _spec.loader is not None
p4: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p4_task"] = p4
_spec.loader.exec_module(p4)  # helpers only; its suites do not run
t3, t2 = p4.t3, p4.t2

from workers.training import __main__ as cli  # noqa: E402
from workers.training.adapters.axolotl_adapter import checkpoint_manifest as cm  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402

CID = "FTF-0713-P2"
FAILURES: list[str] = []


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def publication(job: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads((job / "publication.json").read_text("ascii"))
    return document


def hashes_suite() -> None:
    record = t3.scratch("rec")
    _comp, job, digest = p4.compiled()
    out = job / "output"
    first = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    store = p4.Store()
    code, result = p4.run_command(
        job, digest, store=store, interpreter=t3.trainer(first, out, record)
    )
    receipt = result.get("receipt", {})
    check(
        f"R1 a cpu run under its lease: COMPLETED (got {code} {result})",
        code == cli.EXIT_SUPPORTED and result.get("status") == "COMPLETED",
    )
    document = publication(job)
    manifest = document.get("manifest", {})
    recorded = manifest.get("manifest_sha256")
    check(
        f"R1 the receipt's manifest_sha256 is the publication manifest's own sha256 "
        f"({receipt.get('manifest_sha256')} vs {recorded})",
        isinstance(recorded, str)
        and len(recorded) == 64
        and receipt.get("manifest_sha256") == recorded
        and recorded == cm.manifest_sha256(manifest),
    )
    # what the compile recorded (`compiled.json`, read back through the command's own loader)
    base = cc.load_compiled_inputs(job, digest).base_manifest_sha256
    check(
        f"R1 the receipt's base_manifest_sha256 is the base manifest the compile recorded and the "
        f"manifest's model section names ({receipt.get('base_manifest_sha256')} vs {base})",
        isinstance(base, str)
        and len(base) == 64
        and receipt.get("base_manifest_sha256") == base
        and manifest.get("model", {}).get("base_manifest_sha256") == base,
    )
    others = {
        receipt.get("publication_sha256"),
        receipt.get("artifact_manifest_sha256"),
        receipt.get("config_sha256"),
        receipt.get("training_config_sha256"),
    }
    check(
        "R1 the two hashes are distinct from each other and from every other hash on the receipt",
        receipt.get("manifest_sha256") != receipt.get("base_manifest_sha256")
        and receipt.get("manifest_sha256") not in others
        and receipt.get("base_manifest_sha256") not in others,
    )
    first_manifest = recorded

    # Killed right after checkpoint 4: the later published files are gone; the command resumes.
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()
    full = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    code, resumed = p4.run_command(
        job, digest, store=store, interpreter=t3.trainer(full, out, record)
    )
    receipt = resumed.get("receipt", {})
    document = publication(job)
    manifest = document.get("manifest", {})
    check(
        f"R2 the resume: COMPLETED from step 4, generation 2 (got {code} {resumed})",
        code == cli.EXIT_SUPPORTED
        and resumed.get("status") == "COMPLETED"
        and receipt.get("resumed_from_step") == 4
        and receipt.get("publication_generation") == 2
        and document.get("generation") == 2,
    )
    check(
        f"R2 the resume's receipt carries the new publication's manifest hash "
        f"({receipt.get('manifest_sha256')} vs {manifest.get('manifest_sha256')}; first "
        f"{first_manifest})",
        receipt.get("manifest_sha256") == manifest.get("manifest_sha256")
        and receipt.get("manifest_sha256") == cm.manifest_sha256(manifest),
    )
    check(
        "R2 ...and the same base manifest hash",
        receipt.get("base_manifest_sha256") == base,
    )

    code, again = p4.run_command(
        job, digest, store=store, interpreter=t3.trainer(full, out, record)
    )
    check(
        f"R3 a complete publication: ALREADY_PUBLISHED, its receipt names the generation only "
        f"({again})",
        code == cli.EXIT_SUPPORTED
        and again.get("status") == "ALREADY_PUBLISHED"
        and again.get("receipt") == {"publication_generation": 2},
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    hashes_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} the run receipt carries the manifest and base hashes: all checks passed")


if __name__ == "__main__":
    main()
