#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P2 -- real-run evidence for the Axolotl supervisor (integration; needs the extra).

A REAL run: `run_training_job` runs the FTF-0705 environment preflight on the real host,
FTF-0706/0707 on a tiny real Llama (one layer, hidden 16) served by the FTF-0706 bucket, the
FTF-R003-P1 compiler, then the pinned Axolotl 0.21.1 in a supervised child on CPU (the explicit
`cpu_proof` profile). The supervisor verifies the checkpoints, loads the produced adapter back and
publishes hashes. Then the real load-back child refuses an adapter whose lora_B weights are
zeroed (it changes nothing) and a corrupt one, and publishes the real one. The real output is
checked against `verify_run_outputs` and against the shape the fast task test's synthetic outputs
assume (tests/tasks/test_ftf_r003_p2.py).

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_r003_p2_real_run.py

GPU (owed, BLOCKED_EXTERNAL until an NVIDIA host exists): the same command with `--profile gpu`
runs `run_training_job(profile="gpu")` on the real host and asserts a completed receipt on cuda;
on a host without a SUPPORTED FTF-0705 profile it prints BLOCKED_EXTERNAL and exits 2.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest.mock
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p2_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p2.py"
)
assert _spec is not None and _spec.loader is not None
t2: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p2_task"] = t2
_spec.loader.exec_module(t2)  # helpers only; its suites do not run

fix, sv, lock, run, sha = t2.fix, t2.sv, t2.lock, t2.run, t2.sha
FAILURES: list[str] = []
CID = "FTF-R003-P2"
REAL: dict[str, Any] = {}


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def acceptance_suite() -> None:
    case = fix.build()
    os.environ["HTTPS_PROXY"] = "http://proxy.invalid:3128"  # never reaches the trainer
    os.environ["HF_TOKEN"] = "hf_worker_secret"
    made: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy(*a: Any, **k: Any) -> str:
        made.append(real_mkdtemp(*a, **k))
        return made[-1]

    started = time.monotonic()
    try:
        with unittest.mock.patch.object(sv.tempfile, "mkdtemp", spy):
            result = run(case)
    finally:
        del os.environ["HTTPS_PROXY"], os.environ["HF_TOKEN"]
    receipt = result.receipt
    job = case.root / case.config.config_sha256
    check("run completed", receipt.status == "completed" and receipt.exit_code == 0)
    check("ran on the CPU proof profile", result.profile == "cpu_proof" and receipt.device == "cpu")
    check(
        "FTF-0705 result recorded",
        result.environment_status in ("SUPPORTED", "BLOCKED") and bool(result.environment_code),
    )
    check(
        "measured wall clock within the run",
        0 < receipt.wall_clock_seconds < time.monotonic() - started,
    )
    check(
        "checkpoints at steps 4 and 8 (16 rows, micro batch 2)",
        [c.step for c in receipt.checkpoints] == [4, 8] and receipt.global_step == 8,
    )
    check(
        "final loss is a finite measured value",
        receipt.final_loss == receipt.final_loss and 0 < receipt.final_loss < 100,
    )
    check("adapter changes the model's logits", receipt.max_logit_delta > 0)
    check(
        "receipt carries both config hashes",
        receipt.training_config_sha256 == case.config.config_sha256
        and receipt.config_sha256 == sha(job / "axolotl" / "config.yml"),
    )
    check("dependency tuple pins axolotl", receipt.dependency_tuple["axolotl"] == "0.21.1")

    entry = lock.build_axolotl_lock_entry(lock.verify_installed_axolotl_lock())
    check(
        "receipt carries the verified component-lock entry",
        receipt.component_lock_sha256 == lock.lock_entry_sha256(entry),
    )

    publication = job / "publication.json"
    check(
        "publication written", publication.is_file() and not (job / "publication.json.tmp").exists()
    )
    check("publication hash recorded", sha(publication) == receipt.publication_sha256)
    document = json.loads(publication.read_text())
    check(
        "publication names the run",
        document["config_sha256"] == receipt.config_sha256
        and document["component_lock_sha256"] == receipt.component_lock_sha256,
    )
    for published in (receipt.artifact, *receipt.checkpoints):
        for name, size, digest in published.files:
            path = published.directory / name
            check(
                f"published {path.name} size and hash",
                path.stat().st_size == size and sha(path) == digest,
            )
    names = {name for name, _s, _d in receipt.artifact.files}
    check(
        "artifact manifest holds the adapter",
        {"adapter_model.safetensors", "adapter_config.json"} <= names,
    )
    check(
        "checkpoint manifests hold the full state",
        all(
            set(sv.REQUIRED_CHECKPOINT_FILES) <= {n for n, _s, _d in c.files}
            for c in receipt.checkpoints
        ),
    )
    log = (job / "run" / "axolotl.log").read_text(errors="replace")
    check("trainer log exists", "Training completed" in log or "train_runtime" in log)
    check(
        "worker secrets never reached the trainer",
        "hf_worker_secret" not in log and "proxy.invalid" not in log,
    )
    check("working directory left empty", list((job / "run" / "cwd").iterdir()) == [])
    lingering = []
    for proc in Path("/proc").iterdir():
        try:
            if os.readlink(proc / "cwd").startswith(str(job)):
                lingering.append(proc.name)
        except OSError:
            continue
    check(f"no trainer or load-check process outlives the run ({lingering})", lingering == [])
    check(
        "this run's own private TMPDIR removed",
        len(made) == 1
        and Path(made[0]).name.startswith("sovra-axl-")
        and not Path(made[0]).exists(),
    )
    check("the prepared-dataset cache removed after the run", not (job / "prepared").exists())
    REAL["output"] = Path(tempfile.mkdtemp(prefix="ftfr003-out-")) / "output"
    shutil.copytree(job / "output", REAL["output"])
    REAL["case"] = case


def real_load_back_suite() -> None:
    """The real load-back child judges real adapters."""
    from safetensors.torch import load_file, save_file

    _case, compiled, job = t2.compiled_job()
    out = job / "output"

    def copying(source: Path) -> str:
        return t2.interpreter(
            f'if [ "$2" = "-m" ]; then cp -r {source} {out}; exit 0; fi\n'
            f'exec {sys.executable} "$@"\n'
        )

    zeroed = Path(tempfile.mkdtemp(prefix="ftfr003-zero-")) / "output"
    shutil.copytree(REAL["output"], zeroed)
    weights = load_file(zeroed / "adapter_model.safetensors")
    save_file(
        {k: v * 0 if "lora_B" in k else v for k, v in weights.items()},
        str(zeroed / "adapter_model.safetensors"),
    )
    corrupt = Path(tempfile.mkdtemp(prefix="ftfr003-bad-")) / "output"
    shutil.copytree(REAL["output"], corrupt)
    (corrupt / "adapter_model.safetensors").write_bytes(b"not safetensors")
    for label, source, code in (
        ("real adapter whose lora_B is zeroed", zeroed, "artifact_not_updated"),
        ("corrupt adapter file", corrupt, "artifact_load_failed"),
    ):
        try:
            t2.supervise(compiled, job, copying(source))
            check(f"{label}: {code} (got no refusal)", False)
        except sv.AxolotlRunError as exc:
            check(f"{label}: {code} (got {exc.code})", exc.code == code)
    good = t2.supervise(compiled, job, copying(REAL["output"]))
    check(
        "the real adapter loads back and publishes",
        good.status == "completed" and good.max_logit_delta > 0,
    )


def real_output_shape_suite() -> None:
    """The real output has the shape the fast test's synthetic outputs assume."""
    output = REAL["output"]
    checkpoints, step, loss = sv.verify_run_outputs(output)
    check("real output verifies", [n for n, _ in checkpoints] == [4, 8] and step == 8 and loss > 0)
    for n, path in checkpoints:
        names = {p.name for p in path.iterdir()}
        check(
            f"checkpoint-{n} holds every required file", set(sv.REQUIRED_CHECKPOINT_FILES) <= names
        )
        state = json.loads((path / "trainer_state.json").read_text())
        check(
            f"checkpoint-{n} trainer state has global_step and losses",
            state["global_step"] == n and any("loss" in r for r in state["log_history"]),
        )
    check(
        "final adapter present",
        {"adapter_config.json", "adapter_model.safetensors"} <= {p.name for p in output.iterdir()},
    )


def gpu_run() -> int:
    """`--profile gpu`: the GPU profile on THIS host -- the real FTF-0705 probe, then the pinned
    Axolotl on CUDA. Without a SUPPORTED NVIDIA profile it reports BLOCKED_EXTERNAL and exits 2:
    never a pass."""
    from workers.training.nvidia_environment_validation import (
        SupportedNvidiaProfile,
        validate_nvidia_environment,
    )

    case = fix.build()
    probed = validate_nvidia_environment(t2.requirements(case.root))
    if not isinstance(probed, SupportedNvidiaProfile):
        print(
            "BLOCKED_EXTERNAL: --profile gpu needs a host with a supported NVIDIA profile "
            f"(FTF-0705 SUPPORTED); this host reports {getattr(probed, 'code', 'blocked')}"
        )
        return 2
    result = run(case, "gpu")
    receipt = result.receipt
    check(
        "gpu run completed on cuda",
        result.profile == "gpu"
        and result.environment_status == "SUPPORTED"
        and receipt.status == "completed"
        and receipt.device == "cuda"
        and receipt.exit_code == 0,
    )
    check(
        "gpu run on exactly the GPUs FTF-0705 qualified (observed by the device probe)",
        receipt.gpu_indices == probed.qualified_device_indices,
    )
    check("gpu run published", receipt.publication_path.is_file() and receipt.max_logit_delta > 0)
    if FAILURES:
        print("\n".join(FAILURES))
        return 1
    print(f"{CID} real supervised Axolotl GPU run: all checks passed")
    return 0


def main() -> None:
    logging.disable(logging.CRITICAL)
    if sys.argv[1:] == ["--profile", "gpu"]:
        sys.exit(gpu_run())
    if sys.argv[1:]:
        print("usage: test_ftf_r003_p2_real_run.py [--profile gpu]")
        sys.exit(64)
    acceptance_suite()
    real_load_back_suite()
    real_output_shape_suite()
    for line in t2.BLOCKED:
        print(line)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} real-run check(s) failed")
        sys.exit(1)
    print(f"{CID} real supervised Axolotl run: all checks passed")


if __name__ == "__main__":
    main()
