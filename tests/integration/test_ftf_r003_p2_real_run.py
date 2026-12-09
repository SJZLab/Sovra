#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P2 -- real-run evidence for the Axolotl supervisor (integration; needs the extra).

A REAL run through the live commands (`python -m workers.training training-job prepare` then
`training-job run`, driven through `workers.training.__main__.main` by tests/tasks/
ftf_r003_live.py): `prepare` runs FTF-0706/0707 on a tiny real Llama (one layer, hidden 16) served
by the FTF-0706 bucket and the FTF-R003-P1 compiler under the job's lease; `run` then runs the
pinned Axolotl 0.21.1 in a supervised child on CPU (`--device cpu`). The supervisor verifies the
checkpoints, loads the produced adapter back and publishes hashes; the command prints its receipt,
and everything else is read from the job directory as the run left it (publication.json, output/,
the logs). Then the real load-back child refuses an adapter whose lora_B weights are
zeroed (it changes nothing) and a corrupt one, and publishes the real one. The real output is
checked against `verify_run_outputs` and against the shape the fast task test's synthetic outputs
assume (tests/tasks/test_ftf_r003_p2.py).

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/integration/test_ftf_r003_p2_real_run.py

GPU (owed, BLOCKED_EXTERNAL until an NVIDIA host exists): the same command with `--profile gpu`
probes the real host (FTF-0705), leases its first qualified GPU and runs both commands with
`--device cuda` on that profile, asserting a completed receipt on cuda; on a host without a
SUPPORTED FTF-0705 profile it prints BLOCKED_EXTERNAL and exits 2.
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

fix, sv, lock, run, sha, live, cc = t2.fix, t2.sv, t2.lock, t2.run, t2.sha, t2.live, t2.cc
FAILURES: list[str] = []
CID = "FTF-R003-P2"
REAL: dict[str, Any] = {}


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def load_back_verdict(job: Path) -> dict[str, Any]:
    """The verdict the run's own load-back child printed (`<job>/run/load_check.log`): the one
    the supervisor published on."""
    lines = (job / "run" / "load_check.log").read_text(errors="replace").splitlines()
    return dict(json.loads(next(line for line in reversed(lines) if line.startswith("{"))))


def acceptance_suite() -> None:
    case = fix.build()
    os.environ["HTTPS_PROXY"] = "http://proxy.invalid:3128"  # never reaches the trainer
    os.environ["HF_TOKEN"] = "hf_worker_secret"
    made: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy(*a: Any, **k: Any) -> str:
        made.append(real_mkdtemp(*a, **k))
        return made[-1]

    profiles = live.Profiles()
    started = time.monotonic()
    try:
        with unittest.mock.patch.object(sv.tempfile, "mkdtemp", spy):
            result = run(case, profiles=profiles)
    finally:
        del os.environ["HTTPS_PROXY"], os.environ["HF_TOKEN"]
    elapsed = time.monotonic() - started
    receipt = result.receipt
    job = case.root / case.config.config_sha256
    check(
        "both commands ended well: PREPARED then COMPLETED, on this job directory",
        result.prepared.get("status") == "PREPARED"
        and result.result.get("status") == "COMPLETED"
        and result.job_directory == job,
    )
    check("run completed", receipt.get("status") == "completed")
    check(
        "ran on the CPU, on no GPU, consulting no hardware profile",
        receipt.get("device") == "cpu"
        and receipt.get("gpu_indices") == []
        and profiles.asked == [],
    )
    beats = result.store.beats
    check(
        "the run beat on its lease from `starting` to the running trainer, within the run",
        len(beats) >= 2
        and beats[0].last_state == "starting"
        and "running" in {beat.last_state for beat in beats}
        and 0 < (beats[-1].sent_at - beats[0].sent_at).total_seconds() < elapsed,
    )
    document = json.loads((job / "publication.json").read_text())
    check(
        "checkpoints at steps 4 and 8 (16 rows, micro batch 2)",
        [c["step"] for c in document["checkpoints"]] == [4, 8] and receipt.get("global_step") == 8,
    )
    final_loss = receipt.get("final_loss")
    check(
        "final loss is a finite measured value",
        type(final_loss) is float and 0 < final_loss < 100,
    )
    verdict = load_back_verdict(job)
    check(
        "adapter changes the model's logits",
        verdict.get("loaded") is True and verdict.get("max_logit_delta", 0) > 0,
    )
    check(
        "receipt carries both config hashes",
        receipt.get("training_config_sha256") == case.config.config_sha256
        and receipt.get("config_sha256") == sha(job / "axolotl" / "config.yml"),
    )
    compiled = cc.load_compiled_inputs(job, result.inputs_sha256).inputs
    check(
        "dependency tuple of the inputs the run verified pins axolotl",
        compiled.dependency_tuple["axolotl"] == "0.21.1"
        and compiled.config_sha256 == receipt.get("config_sha256"),
    )

    entry = lock.build_axolotl_lock_entry(lock.verify_installed_axolotl_lock())
    check(
        "the publication carries the verified component-lock entry",
        document["component_lock_sha256"] == lock.lock_entry_sha256(entry),
    )

    publication = job / "publication.json"
    check(
        "publication written", publication.is_file() and not (job / "publication.json.tmp").exists()
    )
    check("publication hash recorded", sha(publication) == receipt.get("publication_sha256"))
    check(
        "publication names the run",
        document["config_sha256"] == receipt.get("config_sha256")
        and document["training_config_sha256"] == receipt.get("training_config_sha256")
        and document["artifact"]["manifest_sha256"] == receipt.get("artifact_manifest_sha256")
        and document["generation"] == receipt.get("publication_generation") == 1
        and receipt.get("resumed_from_step") is None,
    )
    output = job / "output"
    listed = [(output, document["artifact"]["files"])] + [
        (output / f"checkpoint-{c['step']}", c["files"]) for c in document["checkpoints"]
    ]
    for directory, files in listed:
        check(f"published {directory.name} lists files", bool(files))
        for name, size, digest in files:
            path = directory / name
            check(
                f"published {directory.name}/{path.name} size and hash",
                path.stat().st_size == size and sha(path) == digest,
            )
    names = {name for name, _s, _d in document["artifact"]["files"]}
    check(
        "artifact manifest holds the adapter",
        {"adapter_model.safetensors", "adapter_config.json"} <= names,
    )
    check(
        "checkpoint manifests hold the full state",
        all(
            set(sv.REQUIRED_CHECKPOINT_FILES) <= {n for n, _s, _d in c["files"]}
            for c in document["checkpoints"]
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
    check(
        "the supervisor's receipt for it: child exit 0 and a measured wall clock",
        good.exit_code == 0 and good.wall_clock_seconds > 0,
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
    """`--profile gpu`: `--device cuda` on THIS host -- the real FTF-0705 probe, a lease on its
    first qualified GPU, then both commands and the pinned Axolotl on CUDA. Without a SUPPORTED
    NVIDIA profile it reports BLOCKED_EXTERNAL and exits 2: never a pass."""
    from workers.training.nvidia_environment_validation import SupportedNvidiaProfile

    case = fix.build()
    # The worker's stored profile, read as the commands read it: FTF-0705's answer for this
    # host, narrowed to the leased GPU.
    profiles = t2.HostProfiles(t2.requirements(case.root))
    probed = profiles.probed
    if not isinstance(probed, SupportedNvidiaProfile):
        print(
            "BLOCKED_EXTERNAL: --profile gpu needs a host with a supported NVIDIA profile "
            f"(FTF-0705 SUPPORTED); this host reports {getattr(probed, 'code', 'blocked')}"
        )
        return 2
    leased = next(g for g in probed.gpus if g.index == probed.qualified_device_indices[0])
    try:
        result = run(case, "gpu", profiles=profiles, device_uuid=leased.uuid)
    except live.Refused as refused:
        print(f"FAIL [{CID}] gpu run refused by `training-job {refused.stage}`: {refused.result}")
        return 1
    receipt = result.receipt
    job = result.job_directory
    check(
        "gpu run completed on cuda",
        result.result.get("status") == "COMPLETED"
        and receipt.get("status") == "completed"
        and receipt.get("device") == "cuda",
    )
    check(
        "gpu run on exactly the leased GPU, one FTF-0705 qualified (observed by the device probe)",
        receipt.get("gpu_indices") == [leased.index]
        and profiles.asked == [(live.WORKER, leased.uuid)] * 2,
    )
    publication = job / "publication.json"
    check(
        "gpu run published",
        publication.is_file()
        and sha(publication) == receipt.get("publication_sha256")
        and load_back_verdict(job).get("max_logit_delta", 0) > 0,
    )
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
