#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P2 -- Axolotl supervisor, component lock and the training commands (needs the extra).

This is the fast task test (the mutation gate re-runs it per mutant). It drives the live path --
`python -m workers.training training-job prepare` then `training-job run`, through
`workers.training.__main__.main` (tests/tasks/ftf_r003_live.py; FTF-R003-P5b) -- with FTF-0706 /
FTF-0707, the P1 compiler and the supervisor, the real base artifact and the real installed
Axolotl, but no training run. What stands in is at the commands' own seams only: the stored job,
the object store behind the base-artifact fetch, the heartbeat store, the lease row and the
worker's stored FTF-0705 hardware profile (`HostProfiles` below: FTF-0705's real
`validate_nvidia_environment` on scripted host facts, narrowed to the leased GPU exactly as
`SqlHardwareProfiles` narrows the stored row). Paths that need a trainer use
small executable stand-ins for the INTERPRETER the supervisor launches: isolated fault tests of
the supervisor's own handling (a non-zero exit, a kill, a hang, an exit 0 with missing, partial or
complete output, each load-back verdict). Section 75.1 allows test doubles there, and they never
replace the real-run evidence. That evidence is tests/integration/test_ftf_r003_p2_real_run.py: a
real supervised Axolotl run on a tiny real Llama, the real load-back of its adapter (and of a
zeroed and a corrupt one), and its real output checked against `verify_run_outputs`.

Acceptance (P2 part): "Run pinned CLI/package in isolated ... worker, disable telemetry/external
callbacks and preserve leases/budgets/hash publication." Negative (P2 part): "Reject shell/config
URL injection, remote model download, final data mount, ... partial checkpoint and child-process
exit reported as completed artifact."

BLOCKED_EXTERNAL (reported loudly, never a pass): the GPU worker run -- with no stored SUPPORTED
profile for the leased GPU, `--device cuda` is asserted BLOCKED `profile_missing` at
`training-job prepare`, and the GPU run itself is reported as BLOCKED_EXTERNAL.

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/tasks/test_ftf_r003_p2.py
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import email.message
import functools
import hashlib
import importlib.util
import inspect
import io
import json
import logging
import math
import os
import shutil
import stat
import sys
import tempfile
import time
import types
import unittest.mock
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ftf_r003_fixture as fix  # noqa: E402
import ftf_r003_live as live  # noqa: E402

ROOT = fix.ROOT
from scripts.architecture_lock import (  # noqa: E402
    COMPONENT_LOCK_SCHEMA_PATH,
    load_json,
    validate_instance,
)
from workers.data.immutable_split_manifest import role_sha256  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import training_job_prepare as tp  # noqa: E402
from workers.training.adapters.axolotl_adapter import component_lock as lock  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import (  # noqa: E402
    device_probe,
    load_check,
)
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    EnvironmentRequirements,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)
from workers.training.object_store_probe import ENV_VARS  # noqa: E402

FAILURES: list[str] = []
BLOCKED: list[str] = []
CID = "FTF-R003-P2"
cli = live.cli
# The module that owns the CPU cap (`CPU_PROOF_MAX_PARAMETERS`): `training-job prepare`. Files
# that load this one as a helper read it as `tr`.
tr = tp
# The old stage's profile names, as the commands' `--device` values.
DEVICE_OF = {"cpu_proof": "cpu", "gpu": "cuda"}


def _identical_copy(source: Path, target: Path) -> Path:
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    return target


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # scripts/mutation_gate.py sets this only while a mutant is under test, never for the
            # baseline: the first failed check already kills the mutant, so stop here instead of
            # running the real-child suites to the end. The failure is recorded first, so even a
            # caller that swallowed this exit could not turn the run into a pass.
            print(FAILURES[-1])
            sys.exit(1)


def requirements(root: Path) -> EnvironmentRequirements:
    return EnvironmentRequirements(
        min_gpu_vram_gb=1,
        require_bf16=False,
        storage_path=str(root),
        min_free_storage_bytes=1,
        object_store=None,
    )


def run(case: fix.Case, profile: str = "cpu_proof", **over: Any) -> live.Trained:
    """The live path for the case: `training-job prepare` then `training-job run` under one
    lease (`live.train`), on `--device cpu` (`cpu_proof` / `cpu`) or `--device cuda` (`gpu` /
    `cuda`); any other value is passed to the commands as it is. `over` are `live.train`'s
    keywords (`store`, `profiles`, `device_uuid`, `interpreter`, `source`, `fetch`). Raises
    `live.Refused` (typed `code`, `reason`, `state`, and the refusing command in `stage`)."""
    return live.train(case, device=DEVICE_OF.get(profile, profile), **over)


def usage_refused(label: str, case: fix.Case, device: str) -> None:
    """A `--device` that is not `cpu` or `cuda` is a usage error (exit 2) of both commands:
    nothing is read, written, beaten or run."""
    store = live.Store()
    code, printed = live.prepare_command(case, device=device, store=store)
    check(
        f"{label}: `training-job prepare --device {device}` is a usage error "
        f"(got exit {code}, {sorted(printed)})",
        code == cli.EXIT_USAGE and sorted(printed) == ["stderr"],
    )
    code, printed = live.run_command(
        case.root / case.config.config_sha256, "0" * 64, device=device, store=store
    )
    check(
        f"{label}: `training-job run --device {device}` is a usage error "
        f"(got exit {code}, {sorted(printed)})",
        code == cli.EXIT_USAGE and sorted(printed) == ["stderr"],
    )
    check(
        f"{label}: nothing asked of the lease, beaten or written",
        store.asked == [] and store.beats == [] and list(case.root.iterdir()) == [],
    )


def nothing_left(case: fix.Case) -> bool:
    """No job directory and no owner marker in the case's workspace."""
    name = case.config.config_sha256
    return not (case.root / name).exists() and not (case.root / (name + tp.MARKER_SUFFIX)).exists()


def expect(
    label: str, action: Callable[[], object], code: str, reason: str | None = None
) -> Exception | None:
    """Expects a typed refusal `code`; with `reason`, also its static reason (or lock detail)."""
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got})", got == code)
        if reason is not None:
            said = getattr(exc, "reason", getattr(exc, "detail", None))
            check(f"{label}: reason {reason} (got {said})", said == reason)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- a real run ----------------------------------------------------------------------------------


def synthetic_output(target: Path, steps: tuple[int, ...] = (4, 8)) -> Path:
    """A finished run's output tree in the shape the pinned Axolotl writes (checked against a real
    run by tests/integration/test_ftf_r003_p2_real_run.py), for the supervisor's isolated fault
    tests: every required checkpoint file, a trainer state per checkpoint, the final adapter."""
    target.mkdir(parents=True)
    history: list[dict[str, Any]] = []
    total = max(steps)
    for step in range(1, total + 1):
        # FTF-0708-P1: every field a real step record carries that the supervisor reads (epoch,
        # learning rate and the callback's cumulative supervised-token count included)
        history.append(
            {
                "step": step,
                "epoch": step / total,
                "loss": 4.2 - step / 100,
                "grad_norm": 0.4,
                "learning_rate": 0.001,
                "tokens/trainable": 6 * step,
            }
        )
    # The trainer's log_history is CUMULATIVE, as HF / Axolotl write it: each checkpoint's
    # trainer_state.json holds every record up to its step, the evaluation run at each earlier
    # checkpoint step included (right after that step's train record). FTF-0711-F1 (the D5 flake,
    # root-caused by the FTF-0711 certifier): a per-checkpoint log holding only its own eval made
    # a poll that landed between checkpoints store an eval that no later log_history shows.
    logged: list[dict[str, Any]] = []
    for record in history:
        logged.append(record)
        if record["step"] in steps:
            logged.append({"step": record["step"], "eval_loss": 4.1})
    for step in steps:
        checkpoint = target / f"checkpoint-{step}"
        checkpoint.mkdir()
        for name in sv.REQUIRED_CHECKPOINT_FILES:
            (checkpoint / name).write_bytes(f"{name}:{step}".encode())
        state = {
            "global_step": step,
            "log_history": [r for r in logged if r["step"] <= step],
        }
        (checkpoint / "trainer_state.json").write_text(json.dumps(state))
    for name in ("adapter_config.json", "adapter_model.safetensors", "README.md"):
        (target / name).write_bytes(f"final:{name}".encode())
    return target


# -- preflight order on the live commands --------------------------------------------------------


def refused_at_prepare(
    label: str,
    case: fix.Case,
    code: str,
    reason: str | None,
    status: str,
    **over: Any,
) -> live.Refused | None:
    """`training-job prepare` refuses the case with `code` / `reason` and `status`, exits 3,
    never reaches `training-job run`, and leaves no job directory and no marker behind."""
    exc = expect(label, lambda: run(case, **over), code, reason)
    if not isinstance(exc, live.Refused):
        check(f"{label}: a typed refusal of the command (got {exc!r})", False)
        return None
    check(
        f"{label}: refused by `training-job prepare` as {status}, exit 3 "
        f"(got {exc.stage}, {exc.status}, exit {exc.exit_code})",
        (exc.stage, exc.status, exc.exit_code) == ("prepare", status, cli.EXIT_BLOCKED),
    )
    check(f"{label}: no job directory and no marker left", nothing_left(case))
    return exc


def preflight_suite() -> None:
    # `--device cuda` runs only on the worker's stored SUPPORTED profile for the leased GPU. With
    # none stored (every host, a GPU host included): BLOCKED before any beat or work.
    case = fix.build()
    store, profiles = live.Store(), live.Profiles()
    exc = refused_at_prepare(
        "cuda without a stored profile for the leased GPU",
        case,
        "profile_missing",
        None,
        "BLOCKED",
        profile="gpu",
        store=store,
        profiles=profiles,
    )
    check("profile_missing is state blocked", getattr(exc, "state", None) == "blocked")
    check(
        "the stored profile was asked for this worker's leased GPU, and no beat was sent",
        profiles.asked == [(live.WORKER, live.DEVICE_UUID)] and store.beats == [],
    )
    probed = validate_nvidia_environment(requirements(case.root))
    if isinstance(probed, SupportedNvidiaProfile):
        BLOCKED.append("BLOCKED_EXTERNAL: GPU host present; a real cuda run is not covered by P2")
    else:
        BLOCKED.append(
            "BLOCKED_EXTERNAL: isolated GPU worker run -- needs a host with a supported NVIDIA "
            "profile (FTF-0705 SUPPORTED); this host reports "
            f"{getattr(probed, 'code', 'blocked')}"
        )
    usage_refused("unknown device", fix.build(), "tpu")
    for label, ineligible in (
        ("cpu in bf16", fix.build(dtype="bf16")),
        ("cpu with qlora", fix.build(method="qlora")),
    ):
        store = live.Store()
        refused_at_prepare(
            label,
            ineligible,
            "cpu_proof_not_eligible",
            "cpu_runs_fp32_lora_only",
            "BLOCKED",
            store=store,
        )
        check(f"{label}: refused before any load or beat", store.beats == [])

    big = fix.build()
    saved = tp.CPU_PROOF_MAX_PARAMETERS
    tp.CPU_PROOF_MAX_PARAMETERS = 100  # type: ignore[misc]
    try:
        # After the first beat (the cap is judged on the loaded base), so FAILED; the whole job
        # directory goes, its mounted data included.
        refused_at_prepare(
            "base model larger than the CPU bound",
            big,
            "cpu_proof_not_eligible",
            "base_model_too_large_for_cpu_proof",
            "FAILED",
        )
    finally:
        tp.CPU_PROOF_MAX_PARAMETERS = saved  # type: ignore[misc]

    # FTF-0706 refuses remote code before any mount (the job never reaches the trainer).
    files = fix.model_files()
    config = json.loads(files["config.json"])
    config["auto_map"] = {"AutoModelForCausalLM": "evil.Model"}
    files["config.json"] = json.dumps(config).encode()
    remote = fix.build(files=files)
    mounts: list[Path] = []

    def counting_mount(path: Path) -> str:
        mounts.append(path)
        return fix.mount(path)

    store = live.Store()
    refused_at_prepare(
        "remote code in the base artifact",
        remote,
        "remote_code_not_allowed",
        None,
        "BLOCKED",
        store=store,
        source=live.Source(remote, mount=counting_mount),
    )
    check(
        "remote code refused before any mount and before the first beat",
        mounts == [] and store.beats == [],
    )

    final = fix.build()
    final_splits = [
        fix.split("train", final.train, final.train_rows),
        fix.split(
            "final_qualification", final.validation, fix.assignment_rows("final_qualification", 2)
        ),
    ]
    launched = Path(tempfile.mkdtemp(prefix="ftfr003-fin-"))
    # The compile refuses the held-out split (after the mount, so FAILED): the whole job
    # directory goes -- no mounted data, no `run/` -- and no trainer is launched.
    refused_at_prepare(
        "final qualification split",
        final,
        "final_data_refused",
        None,
        "FAILED",
        source=live.Source(final, splits=lambda _case: final_splits),
        interpreter=interpreter(f"touch {launched}/x\nexit 0\n"),
    )
    check("final-data refusal: no trainer launched", not (launched / "x").exists())


# -- the supervisor against misbehaving children -------------------------------------------------


def compiled_job(
    splits: Callable[[fix.Case], list[cc.DatasetSplit]] | None = None,
) -> tuple[fix.Case, cc.CompiledAxolotlInputs, Path]:
    from workers.training.training_job_preparation import prepare_training_job

    case = fix.build()
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    compiled = cc.compile_axolotl_inputs(
        case.config,
        job_directory=prepared.job_directory,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits() if splits is None else splits(case),
    )
    return case, compiled, prepared.job_directory


# FTF-R003-P3: the supervisor runs the preflight child (`-I <preflight_step.py> <config> <scratch>`)
# before the trainer and the checkpoint content child (`-I <checkpoint_check.py> <dir>...`) before
# load-back. These stand-ins answer both with correct verdicts (the synthetic checkpoints hold
# placeholder bytes); the refusals of both are FTF-R003-P3's tests.
PREFLIGHT_STUB = Path(__file__).resolve().with_name("ftf_r003_preflight_stub.py")
CHECKPOINT_STUB = Path(__file__).resolve().with_name("ftf_r003_checkpoint_stub.py")
PREFLIGHT_STANDIN = (
    f'case "$2" in *preflight_step.py) exec {sys.executable} {PREFLIGHT_STUB} "$3";;\n'
    f'  *checkpoint_check.py) shift 2; exec {sys.executable} {CHECKPOINT_STUB} "$@";; esac\n'
)


def interpreter(body: str) -> str:
    """An executable stand-in for the interpreter, receiving the supervisor's exact argv."""
    path = Path(tempfile.mkdtemp(prefix="ftfr003-interp-")) / "python"
    path.write_text("#!/bin/bash\n" + PREFLIGHT_STANDIN + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def supervise(
    compiled: cc.CompiledAxolotlInputs,
    job: Path,
    interp: str,
    seconds: float = 120,
    device: str = "cpu",
    **over: Any,
) -> sv.EngineRunReceipt:
    return sv.supervise_axolotl_run(
        compiled,
        job_directory=job,
        device=device,
        wall_clock_seconds=seconds,
        interpreter=interp,
        **over,
    )


def supervisor_suite() -> None:
    case, compiled, job = compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftfr003-rec-"))
    recorder = interpreter(
        f'printf "%s\\n" "$@" > {record}/argv\nenv > {record}/env\npwd > {record}/cwd\n'
        f"ls -A > {record}/ls\nulimit -c > {record}/core\nulimit -n > {record}/nofile\n"
        f"readlink /proc/$$/fd/0 > {record}/stdin\nmkdir -p {out}\nexit 3\n"
    )
    os.environ.update(
        {
            "HTTPS_PROXY": "http://p.invalid",
            "HF_TOKEN": "hf_x",
            "AWS_SECRET_ACCESS_KEY": "s",
            "PYTHONPATH": "/evil",
        }
    )
    try:
        expect("child exits 3", lambda: supervise(compiled, job, recorder), "child_failed")
    finally:
        for key in ("HTTPS_PROXY", "HF_TOKEN", "AWS_SECRET_ACCESS_KEY", "PYTHONPATH"):
            del os.environ[key]
    argv = (record / "argv").read_text().splitlines()
    check(
        "argument array: -I -m axolotl.cli.train <compiled config>",
        argv == ["-I", "-m", "axolotl.cli.train", str(compiled.config_path)],
    )
    env = dict(
        line.split("=", 1) for line in (record / "env").read_text().splitlines() if "=" in line
    )
    env = {k: v for k, v in env.items() if k not in ("PWD", "SHLVL", "_", "OLDPWD")}
    expected = {
        "PATH",
        "LANG",
        "LC_ALL",
        "HOME",
        "TMPDIR",
        "XDG_CACHE_HOME",
        "HF_HOME",
        "HF_DATASETS_CACHE",
        "TRITON_CACHE_DIR",
        "MPLCONFIGDIR",
        "PYTHONHASHSEED",
        "PYTHONDONTWRITEBYTECODE",
        "TOKENIZERS_PARALLELISM",
        "CUDA_DEVICE_ORDER",
        "CUDA_VISIBLE_DEVICES",
        *cc.OFFLINE_ENVIRONMENT,
    }
    check(
        f"environment is exactly the controlled set (extra: {sorted(set(env) - expected)})",
        set(env) == expected,
    )
    for key, value in cc.OFFLINE_ENVIRONMENT.items():
        check(f"child sees {key}={value}", env.get(key) == value)
    check("no GPU for the CPU device", env.get("CUDA_VISIBLE_DEVICES") == "")
    check(
        "CUDA numbers devices in PCI bus order, as nvidia-smi does",
        env.get("CUDA_DEVICE_ORDER") == "PCI_BUS_ID",
    )
    check("private HOME under the job", env.get("HOME", "").startswith(str(job / "run")))
    check("TMPDIR short (AF_UNIX limit)", len(env.get("TMPDIR", "x" * 200)) < 40)
    check(
        "child cwd is the empty run/cwd",
        (record / "cwd").read_text().strip() == str(job / "run" / "cwd")
        and (record / "ls").read_text() == "",
    )
    check("child stdin is /dev/null", (record / "stdin").read_text().strip() == "/dev/null")
    check(
        "child limits: no core dumps, bounded open files",
        (record / "core").read_text().strip() == "0"
        and (record / "nofile").read_text().strip() == str(sv.MAX_OPEN_FILES),
    )
    check(
        "a cuda child sees exactly its qualified GPU indices, in order",
        sv.child_environment(
            job / "run", interpreter=recorder, gpu_indices=(3, 1), temporary=record
        )["CUDA_VISIBLE_DEVICES"]
        == "3,1",
    )
    check(
        "failed child: output quarantined", not out.exists() and any((job / "quarantine").iterdir())
    )
    check("failed child: nothing published", not (job / "publication.json").exists())

    expect(
        "child killed by a signal",
        lambda: supervise(compiled, job, interpreter("kill -9 $$\n")),
        "child_killed",
    )

    pids = record / "pids"
    hang = interpreter(f"sleep 300 &\necho $! > {pids}\necho $$ >> {pids}\nsleep 300\n")
    started = time.monotonic()
    expect(
        "child exceeds the wall-clock budget",
        lambda: supervise(compiled, job, hang, 2),
        "time_limit_exceeded",
    )
    check("budget enforced promptly", time.monotonic() - started < 30)
    time.sleep(0.5)
    alive = []
    for pid in pids.read_text().split():
        try:  # a killed process this container's init has not reaped yet is a zombie: dead
            status = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            continue
        if status != "Z":
            alive.append(pid)
    check("the whole process group was killed (no trainer descendant survives)", alive == [])

    expect(
        "exit 0 without output",
        lambda: supervise(compiled, job, interpreter("exit 0\n")),
        "artifact_missing",
        "trainer_wrote_no_output",
    )
    partial = interpreter(
        f"mkdir -p {out}/checkpoint-4\n"
        f"echo '{{}}' > {out}/checkpoint-4/adapter_config.json\n"
        f"echo x > {out}/checkpoint-4/adapter_model.safetensors\n"
        f"cp {out}/checkpoint-4/adapter_config.json {out}/\n"
        f"cp {out}/checkpoint-4/adapter_model.safetensors {out}/\nexit 0\n"
    )
    expect(
        "exit 0 with a partial checkpoint",
        lambda: supervise(compiled, job, partial),
        "partial_checkpoint",
    )
    check("partial checkpoint: nothing published", not (job / "publication.json").exists())

    # Exit 0 with a complete output: publication only after the load-back child's verdict.
    # (The real load-back of a real adapter: tests/integration/test_ftf_r003_p2_real_run.py.)
    source = synthetic_output(Path(tempfile.mkdtemp(prefix="ftfr003-syn-")) / "output")

    def trained(load_check: str, code: int = 0) -> str:
        report = record / f"report-{hashlib.sha256(load_check.encode()).hexdigest()[:8]}.txt"
        report.write_text(
            load_check + ("\n" if load_check and not load_check.endswith("\n") else "")
        )
        return interpreter(
            f'if [ "$2" = "-m" ]; then cp -r {source} {out}; exit 0; fi\n'
            f"cat {report}\nexit {code}\n"
        )

    good_report = {"loaded": True, "adapter_tensors": 4, "finite": True, "max_logit_delta": 0.01}
    for label, report, rc, code in (
        (
            "load-back: adapter changes nothing",
            {**good_report, "max_logit_delta": 0.0},
            0,
            "artifact_not_updated",
        ),
        (
            "load-back: negative change",
            {**good_report, "max_logit_delta": -1.0},
            0,
            "artifact_not_updated",
        ),
        (
            "load-back: adapter did not load",
            {**good_report, "loaded": False},
            0,
            "artifact_load_failed",
        ),
        (
            "load-back: logits not finite",
            {**good_report, "finite": False},
            0,
            "artifact_load_failed",
        ),
        (
            "load-back: change is not a number",
            {**good_report, "max_logit_delta": "0.1"},
            0,
            "artifact_load_failed",
        ),
        (
            "load-back: NaN change",
            {**good_report, "max_logit_delta": float("nan")},
            0,
            "artifact_load_failed",
        ),
        (
            "load-back: no tensor count",
            {**good_report, "adapter_tensors": None},
            0,
            "artifact_not_updated",
        ),
        ("load-back: child failed", good_report, 1, "artifact_load_failed"),
    ):
        expect(
            label,
            functools.partial(supervise, compiled, job, trained(json.dumps(report), rc)),
            code,
        )
        check(f"{label}: nothing published", not (job / "publication.json").exists())
        check(f"{label}: output quarantined", not out.exists())
    expect(
        "load-back: no JSON report",
        functools.partial(supervise, compiled, job, trained("not json\n")),
        "artifact_load_failed",
    )
    receipt = supervise(compiled, job, trained("noise\n" + json.dumps(good_report) + "\n"))
    # A later check whose child prints nothing must not inherit that passing verdict.
    shutil.rmtree(out)
    (job / "publication.json").unlink()
    expect(
        "load-back: silent child after an earlier passing check",
        functools.partial(supervise, compiled, job, trained("")),
        "artifact_load_failed",
    )
    check("silent child: nothing published", not (job / "publication.json").exists())
    shutil.rmtree(out, ignore_errors=True)  # keep the next case independent if it published
    (job / "publication.json").unlink(missing_ok=True)
    receipt = supervise(compiled, job, trained(json.dumps(good_report) + "\n"))
    check(
        "complete output + passing load-back publishes",
        receipt.status == "completed" and (job / "publication.json").is_file(),
    )
    check("receipt reports the load-back change", receipt.max_logit_delta == 0.01)
    check("receipt names the device", receipt.device == "cpu" and receipt.gpu_indices == ())
    check(
        "receipt steps and loss come from the trainer state",
        receipt.global_step == 8 and abs(receipt.final_loss - (4.2 - 8 / 100)) < 1e-9,
    )
    published = json.loads((job / "publication.json").read_text())
    check("publication hash recorded", sha(job / "publication.json") == receipt.publication_sha256)
    check(
        "publication names config, training config and lock",
        published["config_sha256"] == compiled.config_sha256
        and published["training_config_sha256"] == compiled.training_config_sha256
        and published["component_lock_sha256"] == receipt.component_lock_sha256,
    )
    for item in (receipt.artifact, *receipt.checkpoints):
        for name, size, digest in item.files:
            path = item.directory / name
            check(
                f"published {name} size and hash",
                path.stat().st_size == size and sha(path) == digest,
            )
    check("checkpoints published at 4 and 8", [c.step for c in receipt.checkpoints] == [4, 8])
    check(
        "manifests differ per checkpoint",
        len({c.manifest_sha256 for c in receipt.checkpoints}) == 2,
    )

    shutil.rmtree(out)
    (job / "publication.json").unlink()
    saved_seconds = sv.LOAD_CHECK_SECONDS
    sv.LOAD_CHECK_SECONDS = 1  # type: ignore[misc]
    hung = interpreter(f'if [ "$2" = "-m" ]; then cp -r {source} {out}; exit 0; fi\nsleep 30\n')
    try:
        expect(
            "load-back child hangs",
            functools.partial(supervise, compiled, job, hung),
            "artifact_load_failed",
            "load_check_timed_out",
        )
    finally:
        sv.LOAD_CHECK_SECONDS = saved_seconds  # type: ignore[misc]
    check("hung load-back: output quarantined", not out.exists())
    rows = compiled.datasets[0].path
    kept = rows.read_bytes()
    vanish = interpreter(f"cp -r {source} {out}\nrm {rows}\nexit 0\n")
    try:
        expect(
            "run inputs unreadable after the trainer",
            functools.partial(supervise, compiled, job, vanish),
            "artifact_missing",
            "run_output_unreadable",
        )
    finally:
        rows.write_bytes(kept)
    check("unreadable run: nothing published", not (job / "publication.json").exists())

    # Refusals before any launch (the recorder would leave a trace if launched).
    launched = interpreter(f"touch {record}/launched\nexit 1\n")
    url = dataclasses.replace(compiled, config_path=Path("https://example.com/axolotl.yml"))
    expect("config given as a URL", lambda: supervise(url, job, launched), "config_url_refused")
    outside = dataclasses.replace(compiled, config_path=case.root / "config.yml")
    (case.root / "config.yml").write_bytes(compiled.config_path.read_bytes())
    expect(
        "config outside <job>/axolotl",
        lambda: supervise(outside, job, launched),
        "config_url_refused",
    )
    expect(
        "recorded config hash differs only in case",
        lambda: supervise(
            dataclasses.replace(compiled, config_sha256=compiled.config_sha256.upper()),
            job,
            launched,
        ),
        "config_file_tampered",
        "config_file_differs_from_compiled_hash",
    )
    original = compiled.config_path.read_bytes()
    compiled.config_path.write_bytes(b"not json")
    expect(
        "config file not JSON (hash matches)",
        lambda: supervise(
            dataclasses.replace(compiled, config_sha256=hashlib.sha256(b"not json").hexdigest()),
            job,
            launched,
        ),
        "config_file_tampered",
        "config_file_not_json",
    )
    compiled.config_path.write_bytes(original)
    edited = json.loads(original)
    edited["learning_rate"] = 0.0009
    compiled.config_path.write_bytes(json.dumps(edited).encode())
    expect(
        "config changed on disk", lambda: supervise(compiled, job, launched), "config_file_tampered"
    )
    edited["hub_model_id"] = "me/model"
    raw = json.dumps(edited).encode()
    compiled.config_path.write_bytes(raw)
    rehashed = dataclasses.replace(compiled, config_sha256=hashlib.sha256(raw).hexdigest())
    expect(
        "config rewritten with a matching hash but a hub push",
        lambda: supervise(rehashed, job, launched),
        "hub_push_refused",
    )
    compiled.config_path.write_bytes(original)
    bad_lock = record / "uv.lock"
    bad_lock.write_text(
        (ROOT / "uv.lock")
        .read_text()
        .replace("3c0af0b1e381617c0df7c97a456ebccb4f1746116e5419c6601d9d15507c10d2", "0" * 64)
    )
    exc = expect(
        "installed axolotl differs from the lock",
        lambda: supervise(compiled, job, launched, lock_path=bad_lock),
        "component_lock_mismatch",
    )
    check("lock mismatch is state blocked", getattr(exc, "state", None) == "blocked")
    out.mkdir()
    expect(
        "fresh run into an existing output",
        lambda: supervise(compiled, job, launched),
        "output_directory_exists",
    )
    shutil.rmtree(out)
    for device in ("CPU", " cpu"):
        expect(
            f"device {device!r}",
            functools.partial(
                sv.supervise_axolotl_run,
                compiled,
                job_directory=job,
                device=device,
                wall_clock_seconds=5,
                interpreter=launched,
            ),
            "device_invalid",
        )
    expect(
        "unknown device",
        lambda: sv.supervise_axolotl_run(
            compiled, job_directory=job, device="tpu", wall_clock_seconds=5, interpreter=launched
        ),
        "device_invalid",
    )
    check("no refused config ever launched a child", not (record / "launched").exists())


# -- completion checks on a real run's output ----------------------------------------------------


def outputs_suite() -> None:
    def variant(edit: Callable[[Path], object]) -> Path:
        target = Path(tempfile.mkdtemp(prefix="ftfr003-v-")) / "output"
        synthetic_output(target)
        edit(target)
        return target

    checkpoints, step, loss = sv.verify_run_outputs(
        synthetic_output(Path(tempfile.mkdtemp(prefix="ftfr003-v-")) / "output")
    )
    check("real output verifies", [n for n, _ in checkpoints] == [4, 8] and step == 8 and loss > 0)

    def state(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
        file = path / "checkpoint-8" / "trainer_state.json"
        doc = json.loads(file.read_text())
        change(doc)
        file.write_text(json.dumps(doc))

    def nan_loss(doc: dict[str, Any]) -> None:
        doc["log_history"][0]["loss"] = float("nan")

    def inf_grad(doc: dict[str, Any]) -> None:
        doc["log_history"][0]["grad_norm"] = float("inf")

    def no_loss(doc: dict[str, Any]) -> None:
        doc["log_history"] = [r for r in doc["log_history"] if "loss" not in r]

    cases: list[tuple[str, Callable[[Path], object], str]] = [
        (
            "optimizer state missing",
            lambda p: (p / "checkpoint-8" / "optimizer.pt").unlink(),
            "partial_checkpoint",
        ),
        (
            "RNG state empty",
            lambda p: (p / "checkpoint-4" / "rng_state.pth").write_bytes(b""),
            "partial_checkpoint",
        ),
        (
            "scheduler missing",
            lambda p: (p / "checkpoint-4" / "scheduler.pt").unlink(),
            "partial_checkpoint",
        ),
        (
            "checkpoint step differs from its trainer state",
            lambda p: state(p, lambda d: d.__setitem__("global_step", 7)),
            "partial_checkpoint",
        ),
        (
            "checkpoint step recorded as a float",
            lambda p: state(p, lambda d: d.__setitem__("global_step", 8.0)),
            "partial_checkpoint",
        ),
        (
            "trainer state unreadable",
            lambda p: (p / "checkpoint-8" / "trainer_state.json").write_text("{"),
            "partial_checkpoint",
        ),
        ("stray checkpoint entry", lambda p: (p / "checkpoint-x").mkdir(), "partial_checkpoint"),
        (
            "checkpoint file instead of directory",
            lambda p: (p / "checkpoint-12").write_text(""),
            "partial_checkpoint",
        ),
        ("NaN loss", lambda p: state(p, nan_loss), "non_finite_loss"),
        ("infinite gradient norm", lambda p: state(p, inf_grad), "non_finite_loss"),
        ("no training loss logged", lambda p: state(p, no_loss), "non_finite_loss"),
        (
            "no checkpoint at all",
            lambda p: [shutil.rmtree(c) for c in p.glob("checkpoint-*")],
            "checkpoint_missing",
        ),
        (
            "final adapter missing",
            lambda p: (p / "adapter_model.safetensors").unlink(),
            "artifact_missing",
        ),
    ]
    for label, edit, code in cases:
        target = variant(edit)
        expect(label, functools.partial(sv.verify_run_outputs, target), code)

    def history(records: list[object]) -> Callable[[Path], object]:
        return lambda p: state(p, lambda d: d.__setitem__("log_history", records))

    reasoned: list[tuple[str, Callable[[Path], object], str, str]] = [
        (
            "stray checkpoint entry (reason)",
            lambda p: (p / "checkpoint-x").mkdir(),
            "partial_checkpoint",
            "unexpected_checkpoint_entry",
        ),
        (
            "checkpoint file instead of directory (reason)",
            lambda p: (p / "checkpoint-12").write_text(""),
            "partial_checkpoint",
            "unexpected_checkpoint_entry",
        ),
        (
            "trainer state is not an object",
            lambda p: (p / "checkpoint-8" / "trainer_state.json").write_text("[]"),
            "partial_checkpoint",
            "trainer_state_unreadable",
        ),
        (
            "log record is not an object",
            history([{"loss": 1.0}, 1]),
            "partial_checkpoint",
            "trainer_state_log_malformed",
        ),
        (
            "NaN eval loss",
            history([{"loss": 1.0}, {"eval_loss": float("nan")}]),
            "non_finite_loss",
            "logged_loss_or_gradient_not_finite",
        ),
        (
            "loss logged as text",
            history([{"loss": "1.0"}]),
            "non_finite_loss",
            "logged_loss_or_gradient_not_finite",
        ),
    ]
    for label, edit, code, reason in reasoned:
        target = variant(edit)
        expect(label, functools.partial(sv.verify_run_outputs, target), code, reason)
    _, _, last = sv.verify_run_outputs(
        variant(history([{"loss": 2.0}, {"LOSS": float("nan"), " loss": "x", "loss": 1.5}]))
    )
    check("only the exact log keys are read; the last loss is reported", last == 1.5)


# -- the component lock --------------------------------------------------------------------------


def lock_suite() -> None:
    verified = lock.verify_installed_axolotl_lock()
    entry = lock.build_axolotl_lock_entry(verified)
    schema = load_json(COMPONENT_LOCK_SCHEMA_PATH)
    definition = schema["$defs"]["componentVersionLock"]
    check(
        "lock entry valid against the frozen schema",
        validate_instance(entry, definition, schema) == [],
    )
    check(
        "entry pins 0.21.1 and the locked wheel",
        entry["package_version"] == "0.21.1"
        and entry["image_digest"]
        == "sha256:3c0af0b1e381617c0df7c97a456ebccb4f1746116e5419c6601d9d15507c10d2",
    )
    check(
        "entry records the Apache-2.0 license",
        entry["source_license_evidence"].startswith("Apache-2.0"),
    )
    check(
        "entry dependencies are the locked ones",
        "torch" in entry["dependencies"] and "transformers" in entry["dependencies"],
    )
    check(
        "lock entry digest is the canonical JSON sha256",
        lock.lock_entry_sha256(entry)
        == hashlib.sha256(
            json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    check(
        "a mutated entry fails the schema",
        validate_instance({**entry, "image_digest": "latest"}, definition, schema) != [],
    )
    tmp = Path(tempfile.mkdtemp(prefix="ftfr003-lock-"))
    text = (ROOT / "uv.lock").read_text()

    def with_lock(new: str) -> Callable[[], object]:
        path = tmp / f"uv-{hashlib.sha256(new.encode()).hexdigest()[:8]}.lock"
        path.write_text(new)
        return lambda: lock.verify_installed_axolotl_lock(path)

    expect(
        "locked wheel not qualified",
        with_lock(
            text.replace(
                "3c0af0b1e381617c0df7c97a456ebccb4f1746116e5419c6601d9d15507c10d2", "1" * 64
            )
        ),
        "component_lock_mismatch",
    )
    expect(
        "locked version differs",
        with_lock(
            text.replace(
                'name = "axolotl"\nversion = "0.21.1"', 'name = "axolotl"\nversion = "0.21.0"'
            )
        ),
        "component_lock_mismatch",
    )
    expect(
        "lock unreadable",
        lambda: lock.verify_installed_axolotl_lock(tmp / "missing.lock"),
        "component_lock_mismatch",
    )
    expect(
        "lock without axolotl",
        with_lock(text.replace('name = "axolotl"\n', 'name = "axolotl-x"\n')),
        "component_lock_mismatch",
    )

    # The real install is never written: its bytes are altered only as the lock check reads them
    # (an unrecorded file in the real package is covered by the synthetic suite below).
    site = Path(str(lock._installed_distribution().locate_file("")))
    target = site / "axolotl" / "__init__.py"
    real_read_bytes = Path.read_bytes

    def tampered_read(self: Path) -> bytes:
        data = real_read_bytes(self)
        return data + b"\n# tampered\n" if self == target else data

    with unittest.mock.patch.object(Path, "read_bytes", tampered_read):
        expect(
            "installed file differs from RECORD (as read)",
            lock.verify_installed_axolotl_lock,
            "component_lock_mismatch",
            "installed file differs from RECORD",
        )
    check("the real install verifies unchanged", lock.verify_installed_axolotl_lock() == verified)


# -- the lock checks against a synthetic installed distribution ----------------------------------

_WHEEL = "ab" * 32
_APACHE = (
    "\n                                 Apache License\n"
    "                           Version 2.0, January 2004\n"
)


def _record_row(path: str, data: bytes, algorithm: str = "sha256") -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
    return f"{path},{algorithm}={digest},{len(data)}"


@dataclasses.dataclass
class LockScenario:
    """One synthetic site-packages + uv.lock; each field is one thing a test can break."""

    installed_version: str = "0.21.1"
    lock_version: str = "0.21.1"
    qualified_version: str = "0.21.1"
    files: dict[str, bytes] = dataclasses.field(
        default_factory=lambda: {"axolotl/__init__.py": b"x = 1\n", "axolotl/cli/train.py": b"y\n"}
    )
    rows: list[str] | None = None  # None: the true RECORD rows of `files`
    record: bool = True
    unrecorded: dict[str, bytes] = dataclasses.field(default_factory=dict)
    license: str | None = _APACHE
    contributors: tuple[str, ...] = lock.NAMESPACE_CONTRIBUTORS
    axolotl_installed: bool = True
    package_table: str | None = None  # replaces the whole [[package]] table when set
    wheels: str = f'[{{ url = "https://files.invalid/axolotl.whl", hash = "sha256:{_WHEEL}" }}]'
    dependencies: str | None = '[{ name = "transformers" }, { name = "torch" }, { name = "torch" }]'
    qualified_content: str | None = None  # None: the true digest of the axolotl rows

    def verify(self) -> lock.VerifiedAxolotlLock:
        site = Path(tempfile.mkdtemp(prefix="ftfr003-site-"))
        dists: dict[str, Any] = {}

        def install(
            name: str, version: str, files: dict[str, bytes], rows: list[str] | None
        ) -> None:
            for path, data in files.items():
                (site / path).parent.mkdir(parents=True, exist_ok=True)
                (site / path).write_bytes(data)
            info = site / f"{name.replace('-', '_')}-{version}.dist-info"
            info.mkdir()
            meta = f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n"
            if name == "axolotl" and self.license is not None:
                meta += "License-File: LICENSE\n"
                (info / "licenses").mkdir()
                (info / "licenses" / "LICENSE").write_text(self.license)
            (info / "METADATA").write_text(meta)
            if rows is not None:
                (info / "RECORD").write_text("\n".join([*rows, f"{info.name}/METADATA,,"]) + "\n")
            dists[name] = metadata.PathDistribution(info)

        true_rows = sorted(_record_row(path, data) for path, data in self.files.items())
        rows = true_rows if self.rows is None else self.rows
        if self.axolotl_installed:
            install("axolotl", self.installed_version, self.files, rows if self.record else None)
        else:
            for path, data in self.files.items():
                (site / path).parent.mkdir(parents=True, exist_ok=True)
                (site / path).write_bytes(data)
        for name in self.contributors:
            own = {f"axolotl/contribs/{name.rsplit('-', 1)[1]}/__init__.py": name.encode()}
            install(name, "0.1.0", own, [_record_row(path, data) for path, data in own.items()])
        for path, data in self.unrecorded.items():
            (site / path).write_bytes(data)
        content = hashlib.sha256(
            "\n".join(
                ",".join(row.split(",")[:2]) for row in true_rows if row.startswith("axolotl/")
            ).encode()
        ).hexdigest()
        package = self.package_table
        if package is None:
            package = (
                f'[[package]]\nname = "axolotl"\nversion = "{self.lock_version}"\n'
                + ("" if self.dependencies is None else f"dependencies = {self.dependencies}\n")
                + f"wheels = {self.wheels}\n"
            )
        lock_path = site / "uv.lock"
        lock_path.write_text(f'version = 1\nrequires-python = ">=3.12"\n\n{package}')

        def distribution(name: str = lock.DISTRIBUTION_NAME) -> Any:
            if name not in dists:
                raise metadata.PackageNotFoundError(name)
            return dists[name]

        qualified = {
            _WHEEL: (
                self.qualified_version,
                content if self.qualified_content is None else self.qualified_content,
            )
        }
        with (
            unittest.mock.patch.object(lock, "_installed_distribution", distribution),
            unittest.mock.patch.object(lock, "QUALIFIED_AXOLOTL_WHEELS", qualified),
        ):
            return lock.verify_installed_axolotl_lock(lock_path)


def synthetic_lock_suite() -> None:
    verified = LockScenario().verify()
    check(
        "synthetic lock verifies with every fact",
        verified
        == lock.VerifiedAxolotlLock(
            package_version="0.21.1",
            wheel_sha256=_WHEEL,
            dependencies=("torch", "transformers"),
            license_evidence="Apache-2.0 (dist-info licenses/LICENSE)",
        ),
    )
    files = LockScenario().files
    first = sorted(files)[0]
    cases: list[tuple[str, LockScenario, str]] = [
        (
            "package is not a table list",
            LockScenario(package_table="package = 1\n"),
            "uv.lock has no package table",
        ),
        ("no package table", LockScenario(package_table=""), "uv.lock has no package table"),
        (
            "near-miss package name",
            LockScenario(package_table='[[package]]\nname = "Axolotl"\nversion = "0.21.1"\n'),
            "uv.lock axolotl entry count",
        ),
        ("no wheels", LockScenario(wheels="[]"), "uv.lock axolotl wheel count"),
        (
            "two wheels",
            LockScenario(
                wheels=f'[{{ hash = "sha256:{_WHEEL}" }}, {{ hash = "sha256:{_WHEEL}" }}]'
            ),
            "uv.lock axolotl wheel count",
        ),
        ("wheel is not a table", LockScenario(wheels='["x"]'), "uv.lock axolotl wheel count"),
        (
            "wheels is not a list",
            LockScenario(wheels=f'{{ hash = "sha256:{_WHEEL}" }}'),
            "uv.lock axolotl wheel count",
        ),
        (
            "wheel hash not text",
            LockScenario(wheels="[{ hash = 1 }]"),
            "uv.lock axolotl wheel hash",
        ),
        (
            "wheel hash not sha256",
            LockScenario(wheels=f'[{{ hash = "md5:{_WHEEL}" }}]'),
            "uv.lock axolotl wheel hash",
        ),
        (
            "locked version differs only in case",
            LockScenario(
                qualified_version="0.21.1A", lock_version="0.21.1a", installed_version="0.21.1a"
            ),
            "locked version",
        ),
        (
            "installed version differs only in case (installed)",
            LockScenario(
                installed_version="0.21.1A", lock_version="0.21.1a", qualified_version="0.21.1a"
            ),
            "installed version",
        ),
        (
            "installed version differs only in case (qualified)",
            LockScenario(
                installed_version="0.21.1a", lock_version="0.21.1A", qualified_version="0.21.1A"
            ),
            "installed version",
        ),
        (
            "axolotl not installed",
            LockScenario(axolotl_installed=False),
            "installed metadata unreadable",
        ),
        ("no license file", LockScenario(license=None), "installed license metadata"),
        (
            "not the Apache license",
            LockScenario(license="MIT License\n"),
            "installed license metadata",
        ),
        ("no RECORD", LockScenario(record=False), "installed RECORD unreadable"),
        (
            "RECORD names a missing file",
            LockScenario(rows=[_record_row("axolotl/gone.py", b"z")]),
            "installed file missing",
        ),
        (
            "RECORD algorithm spelled differently",
            LockScenario(
                rows=[
                    _record_row(path, data, "SHA256" if path == first else "sha256")
                    for path, data in sorted(files.items())
                ]
            ),
            "installed file differs from RECORD",
        ),
        (
            "RECORD hash wrong",
            LockScenario(rows=[_record_row(path, b"other") for path in sorted(files)]),
            "installed file differs from RECORD",
        ),
        (
            "RECORD lists no package file",
            LockScenario(rows=[]),
            "installed RECORD lists no package file",
        ),
        (
            "namespace contributor missing",
            LockScenario(contributors=lock.NAMESPACE_CONTRIBUTORS[:1]),
            "namespace contributor missing",
        ),
        (
            "unrecorded file",
            LockScenario(unrecorded={"axolotl/planted.py": b"p"}),
            "unrecorded file in the installed package",
        ),
        (
            "qualified content differs only in case",
            LockScenario(qualified_content="CONTENT"),
            "installed content",
        ),
        ("no dependencies", LockScenario(dependencies=None), "uv.lock axolotl dependencies"),
        (
            "dependency not a table",
            LockScenario(dependencies='["torch"]'),
            "uv.lock axolotl dependencies",
        ),
        (
            "dependency name not text",
            LockScenario(dependencies="[{ name = 1 }]"),
            "uv.lock axolotl dependencies",
        ),
    ]
    for label, scenario, detail in cases:
        expect(f"lock: {label}", scenario.verify, "component_lock_mismatch", detail)
    content = hashlib.sha256(
        "\n".join(
            ",".join(_record_row(path, data).split(",")[:2]) for path, data in sorted(files.items())
        ).encode()
    ).hexdigest()
    expect(
        "lock: qualified content upper-cased",
        LockScenario(qualified_content=content.upper()).verify,
        "component_lock_mismatch",
        "installed content",
    )


# -- the load-back child's own checks (stand-in torch/peft/transformers/safetensors modules) -----


class _Tensor:
    def __init__(self, values: list[float]) -> None:
        self.values = values

    def __sub__(self, other: _Tensor) -> _Tensor:
        return _Tensor([a - b for a, b in zip(self.values, other.values, strict=True)])

    def abs(self) -> _Tensor:
        return _Tensor([abs(v) for v in self.values])

    def max(self) -> float:
        return max(self.values)

    def all(self) -> bool:
        return all(self.values)


def load_check_main(ids: object, before: list[float], after: list[float]) -> tuple[int, Any]:
    class Model:
        def __init__(self, logits: list[float]) -> None:
            self.logits = logits

        def eval(self) -> None:
            pass

        def __call__(self, *, input_ids: object) -> Any:
            return types.SimpleNamespace(logits=_Tensor(self.logits))

    class Weights:
        def __enter__(self) -> Weights:
            return self

        def __exit__(self, *exc: object) -> None:
            pass

        def keys(self) -> list[str]:
            return ["a", "b", "c"]

    torch = types.ModuleType("torch")
    torch.float32 = "float32"  # type: ignore[attr-defined]
    torch.long = "long"  # type: ignore[attr-defined]
    torch.manual_seed = lambda seed: None  # type: ignore[attr-defined]
    torch.tensor = lambda data, dtype: data  # type: ignore[attr-defined]
    torch.no_grad = contextlib.nullcontext  # type: ignore[attr-defined]
    torch.isfinite = lambda t: _Tensor([math.isfinite(v) for v in t.values])  # type: ignore[attr-defined]
    peft = types.ModuleType("peft")
    peft.PeftModel = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_pretrained=lambda model, path, local_files_only: Model(after)
    )
    safetensors = types.ModuleType("safetensors")
    safetensors.safe_open = lambda path, framework: Weights()  # type: ignore[attr-defined]
    transformers = types.ModuleType("transformers")
    transformers.AutoModelForCausalLM = types.SimpleNamespace(  # type: ignore[attr-defined]
        from_pretrained=lambda path, **kw: Model(before)
    )
    ids_file = Path(tempfile.mkdtemp(prefix="ftfr003-ids-")) / "ids.json"
    ids_file.write_text(json.dumps(ids), "ascii")
    stdout = io.StringIO()
    stand_ins = {
        "torch": torch,
        "peft": peft,
        "safetensors": safetensors,
        "transformers": transformers,
    }
    with unittest.mock.patch.dict(sys.modules, stand_ins), contextlib.redirect_stdout(stdout):
        code = load_check.main(["base", "adapter", str(ids_file)])
    return code, json.loads(stdout.getvalue())


def load_check_suite() -> None:
    code, report = load_check_main([0, 5, 7], [1.0, 2.0], [1.5, 2.0])
    check(
        "load check reports the loaded adapter and its change",
        code == 0
        and report
        == {"loaded": True, "adapter_tensors": 3, "finite": True, "max_logit_delta": 0.5},
    )
    for label, before, after in (
        ("adapted logits not finite", [1.0, 2.0], [1.0, float("nan")]),
        ("base logits not finite", [float("inf"), 2.0], [1.0, 2.0]),
    ):
        code, report = load_check_main([1], before, after)
        check(
            f"load check: {label}",
            code == 0 and report["finite"] is False and report["max_logit_delta"] is None,
        )
    for ids in ("12", [], [1, -1], [1, 1.5], [True], {"0": 1}):
        code, report = load_check_main(ids, [1.0], [2.0])
        check(
            f"load check refuses token ids {ids!r}",
            code == 2 and report == {"loaded": False, "reason": "ids_invalid"},
        )


# -- the whole stage, completing (stand-in trainer and load-back child) --------------------------


def _parameter_count(model: bytes) -> int:
    size = int.from_bytes(model[:8], "little")
    header = json.loads(model[8 : 8 + size])
    return sum(math.prod(v["shape"]) for k, v in header.items() if k != "__metadata__")


def stage_suite() -> None:
    usage_refused("device in capitals", fix.build(), "CPU")
    case = fix.build()
    job = case.root / case.config.config_sha256
    out = job / "output"
    source = synthetic_output(Path(tempfile.mkdtemp(prefix="ftfr003-syn-")) / "output")
    report = Path(tempfile.mkdtemp(prefix="ftfr003-rep-")) / "report.json"
    report.write_text(
        json.dumps({"loaded": True, "adapter_tensors": 4, "finite": True, "max_logit_delta": 0.25})
        + "\n"
    )
    stand_in = interpreter(
        f'if [ "$2" = "-m" ]; then cp -r {source} {out}; exit 0; fi\ncat {report}\nexit 0\n'
    )
    parameters = _parameter_count(fix.model_files()["model.safetensors"])
    saved = tp.CPU_PROOF_MAX_PARAMETERS
    profiles = live.Profiles()
    try:
        # one parameter over the bound: refused, nothing left
        tp.CPU_PROOF_MAX_PARAMETERS = parameters - 1  # type: ignore[misc]
        refused_at_prepare(
            "base model one parameter over the CPU bound",
            fix.build(),
            "cpu_proof_not_eligible",
            "base_model_too_large_for_cpu_proof",
            "FAILED",
        )
        # exactly at the bound: still eligible
        tp.CPU_PROOF_MAX_PARAMETERS = parameters  # type: ignore[misc]
        done = run(case, interpreter=stand_in, profiles=profiles)
    finally:
        tp.CPU_PROOF_MAX_PARAMETERS = saved  # type: ignore[misc]
    check(
        "both commands end well: PREPARED then COMPLETED, for the same job directory",
        done.prepared.get("status") == "PREPARED"
        and done.result.get("status") == "COMPLETED"
        and done.job_directory == job
        and done.inputs_sha256 == sha(job / "axolotl" / "compiled.json"),
    )
    check(
        "the cpu run names its device, no GPU, and consults no hardware profile",
        done.receipt.get("device") == "cpu"
        and done.receipt.get("gpu_indices") == []
        and profiles.asked == [],
    )
    publication = job / "publication.json"
    load_log = (job / "run" / "load_check.log").read_text().splitlines()
    check(
        "the run's receipt is the supervisor's completed one, for the publication on disk",
        done.receipt.get("status") == "completed"
        and done.receipt.get("global_step") == 8
        and done.receipt.get("training_config_sha256") == case.config.config_sha256
        and done.receipt.get("config_sha256") == sha(job / "axolotl" / "config.yml")
        and publication.is_file()
        and done.receipt.get("publication_sha256") == sha(publication),
    )
    check(
        "the load-back verdict the run published on is the load-back child's own",
        bool(load_log) and json.loads(load_log[-1])["max_logit_delta"] == 0.25,
    )
    check(
        "the prepare beat first (`starting`) and the run beat on the same lease",
        len(done.store.beats) >= 2
        and done.store.beats[0].last_state == "starting"
        and done.store.bound == (live.PROJECT, live.JOB, live.WORKER),
    )


# -- the P1 certification advisories (now P2's DoD) ----------------------------------------------


def _published_job() -> tuple[fix.Case, cc.CompiledAxolotlInputs, Path, str]:
    """A compiled job that ran to completion under a stand-in trainer (synthetic output, passing
    load-back verdict), so `<job>/publication.json` lists checkpoints 4 and 8."""
    case, compiled, job = compiled_job()
    out = job / "output"
    source = synthetic_output(Path(tempfile.mkdtemp(prefix="ftfr003-syn-")) / "output")
    report = Path(tempfile.mkdtemp(prefix="ftfr003-rep-")) / "report.json"
    report.write_text(
        json.dumps({"loaded": True, "adapter_tensors": 4, "finite": True, "max_logit_delta": 0.5})
        + "\n"
    )
    stand_in = interpreter(
        f'if [ "$2" = "-m" ]; then cp -r {source} {out}; exit 0; fi\ncat {report}\nexit 0\n'
    )
    supervise(compiled, job, stand_in)
    return case, compiled, job, stand_in


def _rewritten(compiled: cc.CompiledAxolotlInputs, document: dict[str, Any], name: str) -> Any:
    """`compiled` pointing at a config written after compile, with its hash recorded (the case
    where the config hash check alone cannot catch the swap)."""
    raw = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    path = compiled.config_path.with_name(name)
    path.write_bytes(raw)
    return dataclasses.replace(
        compiled,
        config_path=path,
        config=types.MappingProxyType(document),
        config_sha256=hashlib.sha256(raw).hexdigest(),
    )


def _served(splits: list[cc.DatasetSplit], _case: fix.Case) -> list[cc.DatasetSplit]:
    """A stored job's splits reader that serves exactly `splits`."""
    return splits


def advisory_suite() -> None:
    record = Path(tempfile.mkdtemp(prefix="ftfr003-adv-"))
    launched = interpreter(f"touch {record}/launched\nexit 1\n")

    # 1. inputs bound: config names exactly the compiled files, which still hash as compiled.
    case, compiled, job = compiled_job()
    axl = job / cc.COMPILE_DIRECTORY
    train_file, validation_file = axl / "train.jsonl", axl / "validation.jsonl"
    base = json.loads(compiled.config_path.read_bytes())

    def guarded(edit: Callable[[dict[str, Any]], object]) -> Callable[[], None]:
        cfg = json.loads(json.dumps(base))
        edit(cfg)
        return lambda: cc.check_axolotl_config(cfg, job)

    (axl / "other.jsonl").write_bytes(train_file.read_bytes())
    for label, edit, code in (
        (
            "datasets names validation.jsonl",
            lambda c: c["datasets"][0].update(path=str(validation_file)),
            "dataset_path_not_bound",
        ),
        (
            "test_datasets names train.jsonl",
            lambda c: c["test_datasets"][0].update(path=str(train_file)),
            "dataset_path_not_bound",
        ),
        (
            "datasets names another file in <job>/axolotl",
            lambda c: c["datasets"][0].update(path=str(axl / "other.jsonl")),
            "dataset_path_not_bound",
        ),
        (
            "test_datasets dropped",
            lambda c: c.pop("test_datasets"),
            "config_value_invalid",
        ),
    ):
        expect(f"guard: {label}", guarded(edit), code)
    swapped = json.loads(json.dumps(base))
    swapped["datasets"][0]["path"], swapped["test_datasets"][0]["path"] = (
        str(validation_file),
        str(train_file),
    )
    expect(
        "config with swapped dataset paths, rewritten after compile with a matching hash",
        lambda: supervise(_rewritten(compiled, swapped, "swapped.yml"), job, launched),
        "dataset_path_not_bound",
    )
    expect(
        "compiled record names the files in the other order",
        lambda: supervise(
            dataclasses.replace(compiled, datasets=compiled.datasets[::-1]), job, launched
        ),
        "dataset_file_tampered",
        "config_names_other_dataset_files",
    )
    kept_train, kept_validation = train_file.read_bytes(), validation_file.read_bytes()
    try:
        train_file.write_bytes(kept_validation)
        validation_file.write_bytes(kept_train)
        expect(
            "train and validation files swapped after compile",
            lambda: supervise(compiled, job, launched),
            "dataset_file_tampered",
            "dataset_file_differs_from_compiled_hash",
        )
        train_file.write_bytes(kept_train)
        validation_file.write_bytes(kept_validation[:-2] + b"]\n")
        expect(
            "validation file edited after compile",
            lambda: supervise(compiled, job, launched),
            "dataset_file_tampered",
            "dataset_file_differs_from_compiled_hash",
        )
        validation_file.write_bytes(kept_validation)
        validation_file.unlink()
        expect(
            "validation file removed after compile (the guard's local-path check)",
            lambda: supervise(compiled, job, launched),
            "path_not_local",
        )
        validation_file.write_bytes(kept_validation)

        def unreadable(path: Path) -> str:
            raise PermissionError(path)

        with unittest.mock.patch.object(sv, "_sha256_file", unreadable):
            expect(
                "dataset file unreadable at the pre-launch hash",
                lambda: supervise(compiled, job, launched),
                "dataset_file_tampered",
                "dataset_file_unreadable",
            )
    finally:
        train_file.write_bytes(kept_train)
        validation_file.write_bytes(kept_validation)
    check("a tampered input never launched the trainer", not (record / "launched").exists())

    # 2. resume only from a checkpoint this job published, unchanged since.
    case, compiled, job, stand_in = _published_job()
    out = job / "output"
    resume_base = dict(compiled.config)
    for label, target in (
        ("<job>/axolotl", job / cc.COMPILE_DIRECTORY),
        ("<job>/run", job / "run"),
        ("<job>/output itself", out),
        ("a non-checkpoint output sub-directory", out / "checkpoint-x"),
        ("a zero-padded checkpoint name", out / "checkpoint-04"),
        ("a checkpoint of another job", case.root / "output" / "checkpoint-4"),
        (
            "<job>/<other>/checkpoint-4 while <job>/output/checkpoint-4 is published",
            job / "other" / "checkpoint-4",
        ),
    ):
        target.mkdir(parents=True, exist_ok=True)
        refusal = "resume_incompatible" if target.is_relative_to(job) else "path_not_local"
        expect(
            f"guard: resume from {label}",
            functools.partial(
                cc.check_axolotl_config,
                {**resume_base, "resume_from_checkpoint": str(target)},
                job,
            ),
            refusal,
        )
    for name in ("checkpoint-x", "checkpoint-04"):
        (out / name).rmdir()
    shutil.copytree(out / "checkpoint-4", job / "other" / "checkpoint-4", dirs_exist_ok=True)

    def resume(step: int, name: str) -> Any:
        target = out / f"checkpoint-{step}"
        return _rewritten(compiled, {**resume_base, "resume_from_checkpoint": str(target)}, name)

    publication = job / "publication.json"
    published = publication.read_bytes()
    pristine = Path(tempfile.mkdtemp(prefix="ftfr003-pristine-")) / "output"
    shutil.copytree(out, pristine)

    def reset() -> None:
        """Each case starts from the published state (a launched case quarantines the output)."""
        shutil.rmtree(out, ignore_errors=True)
        shutil.copytree(pristine, out)
        publication.write_bytes(published)

    def changed_weights() -> None:
        weights = out / "checkpoint-4" / "adapter_model.safetensors"
        weights.write_bytes(weights.read_bytes() + b"x")

    def other_config() -> None:
        other = json.loads(published)
        other["training_config_sha256"] = "0" * 64
        publication.write_text(json.dumps(other))

    cases: tuple[tuple[str, Callable[[], object], int, str], ...] = (
        (
            "changed since publication",
            changed_weights,
            4,
            "checkpoint_changed_since_publication",
        ),
        (
            "with a planted file",
            lambda: (out / "checkpoint-4" / "extra.bin").write_bytes(b"planted"),
            4,
            "checkpoint_changed_since_publication",
        ),
        (
            "that was never published",
            lambda: (out / "checkpoint-6").mkdir(),
            6,
            "checkpoint_not_published",
        ),
        (
            "published under another training config",
            other_config,
            4,
            "checkpoint_from_another_training_config",
        ),
        ("with nothing published", publication.unlink, 4, "no_published_checkpoint"),
    )
    for n, (label, tamper, step, reason) in enumerate(cases):
        reset()
        tamper()
        expect(
            f"resume from a checkpoint {label}",
            functools.partial(supervise, resume(step, f"r{n}.yml"), job, launched),
            "resume_incompatible",
            reason,
        )
    reset()
    tcs = compiled.training_config_sha256
    for label, edit, step, reason in (
        (
            "publication's training config in capitals",
            lambda d: d.update(training_config_sha256=tcs.upper()),
            4,
            "checkpoint_from_another_training_config",
        ),
        (
            "publication's training config not a string",
            lambda d: d.update(training_config_sha256=None),
            4,
            "checkpoint_from_another_training_config",
        ),
        (
            "published checkpoint directory gone",
            lambda d: d["checkpoints"].append({**d["checkpoints"][0], "step": 12}),
            12,
            "published_checkpoint_missing",
        ),
        (
            "checkpoint published twice",
            lambda d: d["checkpoints"].append(d["checkpoints"][0]),
            4,
            "checkpoint_not_published",
        ),
        (
            "publication not an object",
            lambda d: d.clear(),
            4,
            "checkpoint_from_another_training_config",
        ),
    ):
        document = json.loads(published)
        edit(document)
        publication.write_text(json.dumps(document if document else []))
        expect(
            f"trusted_resume_checkpoint: {label}",
            functools.partial(
                sv.trusted_resume_checkpoint,
                job,
                out / f"checkpoint-{step}",
                tcs,
                config=compiled.config,
            ),
            "resume_incompatible",
            reason,
        )
    reset()
    for label, path in (
        (
            "an identical copy of a published checkpoint elsewhere in the job",
            job / "other" / "checkpoint-4",
        ),
        ("a non-checkpoint name under <job>/output", out / "checkpoint-x"),
        ("a checkpoint under the job root", job / "checkpoint-4"),
    ):
        expect(
            f"trusted_resume_checkpoint: {label}",
            functools.partial(sv.trusted_resume_checkpoint, job, path, tcs, config=compiled.config),
            "resume_incompatible",
            "checkpoint_is_not_a_published_location",
        )
    check(
        "trusted_resume_checkpoint returns this job's own checkpoint",
        sv.trusted_resume_checkpoint(job, out / "checkpoint-8", tcs, config=compiled.config)
        == out / "checkpoint-8",
    )
    # FTF-0713-F1: the base the checkpoint was trained on is the base the config names, on disk
    # now; FTF-0713-F2: the recorded dataloader position is the compiled config's.
    base_dir = Path(compiled.config["base_model"])
    other_base = job.parent / f"{job.name}-other-base"
    shutil.rmtree(other_base, ignore_errors=True)
    shutil.copytree(base_dir, other_base)
    first = sorted(p for p in other_base.rglob("*") if p.is_file())[0]
    first.write_bytes(first.read_bytes() + b"\n")
    extra_base = job.parent / f"{job.name}-extra-base"
    shutil.rmtree(extra_base, ignore_errors=True)
    shutil.copytree(base_dir, extra_base)
    (extra_base / "extra.txt").write_text("x")
    seed = compiled.config["seed"]
    for label, change, reason in (
        (
            "a base with one file changed",
            {"base_model": str(other_base)},
            "checkpoint_from_another_base",
        ),
        (
            "a base with one file added",
            {"base_model": str(extra_base)},
            "checkpoint_from_another_base",
        ),
        ("another seed", {"seed": seed + 1}, "dataloader_position_differs_from_compiled_config"),
        (
            "the seed as text",
            {"seed": str(seed)},
            "dataloader_position_differs_from_compiled_config",
        ),
        (
            "sample packing on",
            {"sample_packing": True},
            "dataloader_position_differs_from_compiled_config",
        ),
        (
            "sample packing unset",
            {"sample_packing": None},
            "dataloader_position_differs_from_compiled_config",
        ),
        (
            "one dataloader worker",
            {"dataloader_num_workers": 1},
            "dataloader_position_differs_from_compiled_config",
        ),
        (
            "dataloader workers as False",
            {"dataloader_num_workers": False},
            "dataloader_position_differs_from_compiled_config",
        ),
    ):
        expect(
            f"trusted_resume_checkpoint (FTF-0713-F1/F2): {label}",
            functools.partial(
                sv.trusted_resume_checkpoint,
                job,
                out / "checkpoint-8",
                tcs,
                config={**compiled.config, **change},
            ),
            "resume_incompatible",
            reason,
        )
    check(
        "FTF-0713-F1: an identical copy of the base elsewhere is the same base",
        sv.trusted_resume_checkpoint(
            job,
            out / "checkpoint-8",
            tcs,
            config={
                **compiled.config,
                "base_model": str(_identical_copy(base_dir, job.parent / f"{job.name}-same-base")),
            },
        )
        == out / "checkpoint-8",
    )
    for directory in (other_base, extra_base, job.parent / f"{job.name}-same-base"):
        shutil.rmtree(directory, ignore_errors=True)
    check("an untrusted resume never launched the trainer", not (record / "launched").exists())
    expect(
        "resume from this job's own unchanged published checkpoint reaches the launch",
        lambda: supervise(resume(4, "r-ok.yml"), job, launched),
        "child_failed",
    )
    check("the trusted resume launched", (record / "launched").exists())
    (record / "launched").unlink()

    # 3. the split identity is computed from the served rows, never taken from the caller.
    rows = fix.assignment_rows("train", len(fix.build().train))
    server_train = role_sha256(rows)
    other_rows = [dataclasses.replace(r, record_sha256="e" * 64) for r in rows]
    for label, make, reason in (
        (
            "declared = the frozen hash, but other rows served",
            lambda t: cc.DatasetSplit("train", server_train, t, other_rows),
            "split_differs_from_frozen_manifest",
        ),
        (
            "declared identity differs from the served rows",
            lambda t: cc.DatasetSplit("train", "d" * 64, t, rows),
            "declared_identity_differs_from_rows",
        ),
        (
            "declared identity is the computed one in capitals",
            lambda t: cc.DatasetSplit("train", server_train.upper(), t, rows),
            "declared_identity_differs_from_rows",
        ),
        (
            "declared identity is the computed one with a trailing space",
            lambda t: cc.DatasetSplit("train", server_train + " ", t, rows),
            "declared_identity_differs_from_rows",
        ),
        (
            "declared identity is not a string",
            lambda t: cc.DatasetSplit("train", None, t, rows),  # type: ignore[arg-type]
            "declared_identity_differs_from_rows",
        ),
        (
            "declared identity is not ASCII",
            lambda t: cc.DatasetSplit("train", "\u00e9" * 64, t, rows),
            "declared_identity_differs_from_rows",
        ),
        (
            "served rows carry another role",
            lambda t: cc.DatasetSplit(
                "train",
                server_train,
                t,
                [dataclasses.replace(r, role="validation") for r in rows],
            ),
            "split_row_has_another_role",
        ),
        (
            "served rows are plain mappings",
            lambda t: cc.DatasetSplit(
                "train",
                server_train,
                t,
                [dataclasses.asdict(r) for r in rows],  # type: ignore[misc]
            ),
            "split_rows_are_not_assignment_rows",
        ),
        (
            "served rows are a generator",
            lambda t: cc.DatasetSplit("train", server_train, t, iter(rows)),  # type: ignore[arg-type]
            "split_rows_are_not_assignment_rows",
        ),
        (
            "no rows served",
            lambda t: cc.DatasetSplit("train", server_train, t),
            "rows_differ_from_frozen_manifest_count",
        ),
        (
            "one row fewer served",
            lambda t: cc.DatasetSplit("train", server_train, t, rows[:-1]),
            "rows_differ_from_frozen_manifest_count",
        ),
    ):
        case = fix.build()
        check(
            f"{label}: fixture frozen hash",
            case.config.doc["server"]["train_role_sha256"] == server_train,
        )
        served = [make(case.train), fix.split("validation", case.validation, case.validation_rows)]
        # Through `training-job prepare`: its compile refuses the served split (after the mount,
        # so FAILED), the job directory goes and `training-job run` is never reached.
        refused_at_prepare(
            f"stage: {label}",
            case,
            "dataset_count_mismatch"
            if reason == "rows_differ_from_frozen_manifest_count"
            else "dataset_identity_mismatch",
            reason,
            "FAILED",
            source=live.Source(case, splits=functools.partial(_served, served)),
        )
    _case, as_tuple, _job = compiled_job(
        lambda c: [
            cc.DatasetSplit(
                "train", c.config.doc["server"]["train_role_sha256"], c.train, tuple(c.train_rows)
            ),
            fix.split("validation", c.validation, c.validation_rows),
        ]
    )
    check(
        "rows served as a tuple are accepted; the recorded identity is the computed one",
        [f.role_sha256 for f in as_tuple.datasets]
        == [
            _case.config.doc["server"]["train_role_sha256"],
            _case.config.doc["server"]["validation_role_sha256"],
        ],
    )

    # 4. plugins: only the pinned release's own built-ins, from the axolotl distribution.
    import axolotl.integrations.base as axl_base

    real_points = metadata.entry_points(group=cc.PLUGIN_ENTRY_POINT_GROUP)
    check(
        "installed plugin entry points are exactly the pinned built-ins",
        {(p.dist.name if p.dist else None, p.value.replace(":", ".")) for p in real_points}
        == {("axolotl", name) for name in cc.PINNED_BUILTIN_PLUGINS},
    )
    check(
        "the release's get_builtin_plugins() is exactly the pinned built-ins",
        set(axl_base.get_builtin_plugins()) == set(cc.PINNED_BUILTIN_PLUGINS),
    )
    cc.check_installed_plugins(axl_base.get_builtin_plugins())  # the real install passes
    third_party = metadata.EntryPoint(
        "evil", "evil_pkg.plugin:EvilPlugin", cc.PLUGIN_ENTRY_POINT_GROUP
    )
    imposter = metadata.EntryPoint(
        "expert-parallel",
        "axolotl.integrations.expert_parallel:ExpertParallelPlugin",
        cc.PLUGIN_ENTRY_POINT_GROUP,
    )._for(types.SimpleNamespace(name="not-axolotl"))  # type: ignore[attr-defined]
    real_entry_points = metadata.entry_points

    def with_points(extra: Any) -> Callable[..., Any]:
        def points(**kwargs: Any) -> Any:
            found = list(real_entry_points(**kwargs))
            if kwargs.get("group") == cc.PLUGIN_ENTRY_POINT_GROUP:
                found.append(extra)
            return found

        return points

    case, compiled, job = compiled_job()
    for label, extra in (
        ("a third-party plugin", third_party),
        ("a built-in name from another distribution", imposter),
    ):
        with unittest.mock.patch.object(cc.metadata, "entry_points", with_points(extra)):
            expect(
                f"compile with {label} installed",
                lambda: cc.validate_with_installed_axolotl(
                    compiled.config_path, compiled.config_sha256
                ),
                "plugin_refused",
            )
            expect(
                f"launch with {label} installed",
                lambda: supervise(compiled, job, launched),
                "plugin_refused",
            )
    with unittest.mock.patch.object(
        axl_base,
        "get_builtin_plugins",
        lambda: (*cc.PINNED_BUILTIN_PLUGINS, "axolotl.integrations.liger.LigerPlugin"),
    ):
        expect(
            "the release reports a built-in outside the pinned set",
            lambda: cc.validate_with_installed_axolotl(
                compiled.config_path, compiled.config_sha256
            ),
            "plugin_refused",
        )
    expect(
        "check_installed_plugins with an extra built-in",
        lambda: cc.check_installed_plugins(["axolotl.integrations.liger.LigerPlugin"]),
        "plugin_refused",
    )
    check("a foreign plugin never launched the trainer", not (record / "launched").exists())

    # 5. the offline environment is set for the validation only, then restored.
    import axolotl.utils.config as axl_config

    seen: dict[str, str | None] = {}
    real_validate = axl_config.validate_config

    def recording(cfg: Any, *a: Any, **k: Any) -> Any:
        seen.update({name: os.environ.get(name) for name in cc.OFFLINE_ENVIRONMENT})
        return real_validate(cfg, *a, **k)

    names = sorted(cc.OFFLINE_ENVIRONMENT)
    os.environ[names[0]] = "worker-value"
    for name in names[1:]:
        os.environ.pop(name, None)
    before = dict(os.environ)
    with unittest.mock.patch.object(axl_config, "validate_config", recording):
        cc.validate_with_installed_axolotl(compiled.config_path, compiled.config_sha256)
    check("validation ran with the offline flags", seen == dict(cc.OFFLINE_ENVIRONMENT))
    check("validation leaves the worker environment unchanged", dict(os.environ) == before)

    def failing(cfg: Any, *a: Any, **k: Any) -> Any:
        raise ValueError("schema")

    with unittest.mock.patch.object(axl_config, "validate_config", failing):
        expect(
            "validation refused by the schema",
            lambda: cc.validate_with_installed_axolotl(
                compiled.config_path, compiled.config_sha256
            ),
            "axolotl_config_rejected",
        )
    check("a refused validation also restores the environment", dict(os.environ) == before)
    os.environ.pop(names[0], None)

    # 6. tracker keys in their underscore forms.
    for key, value in (
        ("swanlab_project", "p"),
        ("swanlab_mode", "cloud"),
        ("swanlab_api_key", "k"),
        ("use_swanlab", True),
        ("swanlab", True),
        ("trackio_project_name", "p"),
        ("comet_project_name", "p"),
        ("wandb_entity", "e"),
        ("mlflow_experiment_name", "e"),
        ("hf_mlflow_log_artifacts", True),
        ("otel_metrics_host", "h"),
    ):
        expect(
            f"guard: {key}",
            functools.partial(cc.check_axolotl_config, {**base, key: value}, job),
            "external_callback_refused",
        )


# -- the independent pre-review's blocking items ------------------------------------------------

_spec0705 = importlib.util.spec_from_file_location(
    "ftf0705_task", ROOT / "tests" / "tasks" / "test_ftf_0705.py"
)
assert _spec0705 is not None and _spec0705.loader is not None
t5: Any = importlib.util.module_from_spec(_spec0705)
sys.modules["ftf0705_task"] = t5
_spec0705.loader.exec_module(t5)  # its scripted FTF-0705 Host only; its suites do not run


A100 = ("NVIDIA A100-SXM4-80GB", 80)


def scripted_gpu_host(
    root: Path,
    total_gib: int = 80,
    gpus: tuple[tuple[str, int], ...] | None = None,
    torch_order: tuple[int, ...] | None = None,
    recorded_order: str | None = None,
) -> Any:
    """FTF-0705's scripted host facts (nvidia-smi, container runtime, torch probe) for `gpus`
    (name, GiB) at host (PCI) indices 0.., default one A100 of `total_gib` GiB, with the job
    workspace as the storage path. The torch probe is FTF-0705's REAL script run against a stand-in
    torch (`t5.run_real_probe`) whose CUDA enumerates in `torch_order` (PCI card per torch index;
    default PCI order) unless CUDA_DEVICE_ORDER is PCI_BUS_ID. With `recorded_order`, the probe
    answer is instead a recorded report in `torch_order` claiming that device order. No real GPU
    is touched."""
    devices = gpus if gpus is not None else ((A100[0], total_gib),)
    order = torch_order if torch_order is not None else tuple(range(len(devices)))
    host = t5.Host()
    host.work_dirs.add(str(root))
    host.dirs["/dev"] = ["null", "nvidia-uvm", "nvidiactl", "zero"] + [
        f"nvidia{i}" for i in range(len(devices))
    ]
    host.commands["nvidia-smi"] = t5.nv.CommandResult(
        0,
        "".join(
            f"{i}, {name}, GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789a{i}, 535.104.05, "
            f"{gib * 1024}, {gib * 1024}, 8.0\n"
            for i, (name, gib) in enumerate(devices)
        ),
        "",
    )
    if recorded_order is None:
        host.machine = t5.scripted_machine(
            [
                (name, gib, f"5f1c2d3e-aaaa-bbbb-cccc-0123456789a{i}")
                for i, (name, gib) in enumerate(devices)
            ],
            fastest=list(order),
        )
        return host
    report = [
        {
            "index": j,
            "name": devices[card][0],
            "capability": [8, 0],
            "total_bytes": devices[card][1] * t5.GIB,
            "free_bytes": devices[card][1] * t5.GIB,
        }
        for j, card in enumerate(order)
    ]
    host.commands[sys.executable] = t5.nv.CommandResult(
        0, t5.torch_report(devices=report, device_order=recorded_order), ""
    )
    return host


def gpu_requirements(root: Path) -> EnvironmentRequirements:
    return EnvironmentRequirements(
        min_gpu_vram_gb=24,
        require_bf16=False,
        storage_path=str(root),
        min_free_storage_bytes=1,
        object_store=t5.Store(),
    )


def gpu_uuid(index: int) -> str:
    """The UUID `scripted_gpu_host` gives the GPU at host (PCI) index `index`."""
    return f"GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789a{index}"


class HostProfiles:
    """The worker's stored FTF-0705 hardware profile, as `training-job prepare` and `run` read it
    (`SqlHardwareProfiles.leased_profile`): what FTF-0705's real `validate_nvidia_environment`
    answered for `host` (scripted facts; None is this host itself), and -- only when that is
    SUPPORTED and qualifies the leased device -- narrowed to that one GPU. Anything else is no
    profile. `probed` is FTF-0705's own answer."""

    def __init__(self, environment: EnvironmentRequirements, host: Any = None) -> None:
        self.probed = validate_nvidia_environment(environment, host)
        self.asked: list[tuple[str, str]] = []

    def leased_profile(self, worker_id: str, device_uuid: str) -> Any:
        self.asked.append((worker_id, device_uuid))
        profile = self.probed
        if not isinstance(profile, SupportedNvidiaProfile):
            return None
        for gpu in profile.gpus:
            if gpu.uuid == device_uuid and gpu.index in profile.qualified_device_indices:
                return dataclasses.replace(
                    profile, gpus=(gpu,), qualified_device_indices=(gpu.index,)
                )
        return None


def review_suite() -> None:
    record = Path(tempfile.mkdtemp(prefix="ftfr003-rev-"))
    launched = interpreter(f"touch {record}/launched\nexit 1\n")

    # (1) the prepared-dataset cache: bound by the guard, empty before launch, removed after.
    case, compiled, job = compiled_job()
    prepared = job / "prepared"
    base = json.loads(compiled.config_path.read_bytes())
    for key, value in (
        ("dataset_prepared_path", str(job / "cache")),
        ("dataset_prepared_path", str(job / "axolotl")),
        ("output_dir", str(job / "output2")),
    ):
        expect(
            f"guard: {key} elsewhere in the job",
            functools.partial(cc.check_axolotl_config, {**base, key: value}, job),
            "job_path_not_bound",
        )
    (prepared / "0123abcd").mkdir(parents=True)
    (prepared / "0123abcd" / "data-00000-of-00001.arrow").write_bytes(b"seeded")
    expect(
        "launch with a seeded prepared-dataset cache",
        lambda: supervise(compiled, job, launched),
        "prepared_cache_present",
        "prepared_dataset_path_not_empty",
    )
    check("a seeded cache is left as evidence, not used", (prepared / "0123abcd").is_dir())
    shutil.rmtree(prepared, ignore_errors=True)
    prepared.write_bytes(b"x")
    expect(
        "launch with a file at the prepared-dataset path",
        lambda: supervise(compiled, job, launched),
        "prepared_cache_present",
    )
    prepared.unlink(missing_ok=True)
    check("a seeded cache never launched the trainer", not (record / "launched").exists())
    prepared.mkdir()
    writes_cache = interpreter(
        f"mkdir -p {prepared}/abc && echo data > {prepared}/abc/x.arrow\n"
        f"touch {record}/launched\nexit 1\n"
    )
    expect(
        "an empty prepared directory launches",
        lambda: supervise(compiled, job, writes_cache),
        "child_failed",
    )
    check("the empty prepared directory was accepted", (record / "launched").exists())
    check("the cache a launch wrote is removed after it", not prepared.exists())
    (record / "launched").unlink()

    # A5: any exception after the launch quarantines the output and removes the TMPDIR.
    made: list[str] = []
    real_mkdtemp = tempfile.mkdtemp

    def spy(*a: Any, **k: Any) -> str:
        made.append(real_mkdtemp(*a, **k))
        return made[-1]

    out = job / "output"
    writes_output = interpreter(f"mkdir -p {out}/checkpoint-4\nexit 0\n")

    def boom(_o: Path) -> Any:
        raise RuntimeError("unexpected")

    with (
        unittest.mock.patch.object(sv.tempfile, "mkdtemp", spy),
        unittest.mock.patch.object(sv, "verify_run_outputs", boom),
    ):
        expect(
            "an unexpected error after the trainer exits",
            lambda: supervise(compiled, job, writes_output),
            "RuntimeError",
        )
    check("unexpected error: output quarantined", not out.exists())
    check("unexpected error: nothing published", not (job / "publication.json").exists())
    check(
        "unexpected error: the run's own TMPDIR removed",
        len(made) == 1 and not Path(made[0]).exists(),
    )

    # (3) `--device cuda` on scripted FTF-0705 host facts: FTF-R003-P2-F1 below. A GPU below the
    # job's memory requirement is not qualified, so the worker holds no SUPPORTED profile for it.
    small = fix.build()
    below = HostProfiles(gpu_requirements(small.root), scripted_gpu_host(small.root, total_gib=16))
    check(
        "FTF-0705 does not qualify a GPU below the job's memory requirement",
        not isinstance(below.probed, SupportedNvidiaProfile),
    )
    exc = refused_at_prepare(
        "cuda on a GPU below the job's memory requirement",
        small,
        "profile_missing",
        None,
        "BLOCKED",
        profile="gpu",
        profiles=below,
        device_uuid=gpu_uuid(0),
        interpreter=launched,
    )
    check("below-requirement GPU is state blocked", getattr(exc, "state", None) == "blocked")
    check("below-requirement GPU: nothing launched", not (record / "launched").exists())


# -- FTF-R003-P2-F1: the certifier's returned items --------------------------------------------

GOOD_LOAD = {"loaded": True, "adapter_tensors": 4, "finite": True, "max_logit_delta": 0.3}


def probe_verdict(*devices: tuple[str, int], available: bool = True) -> str:
    """What `device_probe.py` prints for these visible devices (name, total GiB)."""
    return json.dumps(
        {
            "cuda_available": available,
            "devices": [{"name": n, "total_memory": gib * t5.GIB} for n, gib in devices],
        }
    )


def gpu_host_interpreter(
    record: Path, out: Path, probes: dict[str, str], source: Path | None = None
) -> str:
    """A stand-in interpreter for a GPU host: the device probe answers for whatever GPUs the
    child's own `CUDA_VISIBLE_DEVICES` exposes (`probes[<value>]`; none -> no CUDA), the trainer
    records its environment and copies a complete output, the load-back reports success."""
    directory = Path(tempfile.mkdtemp(prefix="ftfr003-probe-"))
    for key, text in probes.items():
        (directory / f"visible-{key}.json").write_text(text + "\n")
    (directory / "load.json").write_text(json.dumps(GOOD_LOAD) + "\n")
    trainer = f"cp -r {source} {out}; exit 0" if source is not None else "exit 1"
    return interpreter(
        f'if [ "$2" = "-m" ]; then env > {record}/trainer-env; touch {record}/launched; '
        f"{trainer}; fi\n"
        f'case "$2" in *device_probe.py)\n'
        f'  printf "%s\\n" "$@" > {record}/probe-argv; env > {record}/probe-env\n'
        f'  f="{directory}/visible-$CUDA_VISIBLE_DEVICES.json"\n'
        f'  if [ -f "$f" ]; then cat "$f"; else echo \'{probe_verdict(available=False)}\'; fi\n'
        f"  exit 0;;\nesac\n"
        f"cat {directory}/load.json\nexit 0\n"
    )


def env_of(path: Path) -> dict[str, str]:
    lines = path.read_text().splitlines()
    return {
        k: v
        for k, v in (line.split("=", 1) for line in lines if "=" in line)
        if k not in ("PWD", "SHLVL", "_", "OLDPWD")
    }


ONE_A100 = (sv.QualifiedGpu(index=0, name=A100[0], memory_total_bytes=80 * t5.GIB),)


def gpu_dispatch_suite() -> None:
    """(1) `--device cuda` launches on exactly the leased GPU, only when FTF-0705 qualified it
    (the worker's stored profile), and only after a probe child in the trainer's own environment
    observed it; a CPU fallback or another card is `gpu_unavailable` (blocked), never a
    receipt. The supervisor's own multi-GPU launch is proved on the supervisor below."""
    record = Path(tempfile.mkdtemp(prefix="ftfr003-gpu-"))
    source = synthetic_output(Path(tempfile.mkdtemp(prefix="ftfr003-syn-")) / "output")
    a10g = ("NVIDIA A10G", 16)

    def fresh() -> None:
        for name in ("trainer-env", "launched", "probe-argv", "probe-env"):
            (record / name).unlink(missing_ok=True)

    def on_gpu(
        case: fix.Case, profiles: HostProfiles, leased: int, probes: dict[str, str], **over: Any
    ) -> live.Trained:
        """Both commands on `--device cuda`, the lease on the GPU at host index `leased`."""
        fresh()
        over.setdefault(
            "interpreter",
            gpu_host_interpreter(
                record, case.root / case.config.config_sha256 / "output", probes, source
            ),
        )
        return run(case, "gpu", profiles=profiles, device_uuid=gpu_uuid(leased), **over)

    def never_launched(label: str, case: fix.Case, exc: Exception | None, stage: str) -> None:
        job = case.root / case.config.config_sha256
        check(
            f"{label}: BLOCKED by `training-job {stage}`, exit 3",
            isinstance(exc, live.Refused)
            and (exc.stage, exc.status, exc.state, exc.exit_code)
            == (stage, "BLOCKED", "blocked", cli.EXIT_BLOCKED),
        )
        check(
            f"{label}: no trainer launched, nothing published",
            not (record / "launched").exists()
            and not (job / "output").exists()
            and not (job / "publication.json").exists(),
        )

    # FTF-0705-F1, the certifier's case with FTF-0705's REAL torch probe: nvidia-smi (PCI)
    # 0 = A10G 16 GiB, 1 = A100 80 GiB; the machine's CUDA enumerates fastest-first (A100 first)
    # unless told PCI_BUS_ID; the job needs 24 GiB. The probe stand-in answers truthfully for PCI
    # numbering (GPU "0" is the A10G), so a run qualified on torch's fastest-first index 0 would
    # pass its own device check on the unqualified A10G. It must run on the A100, GPU 1.
    swapped = fix.build()
    swapped_host = HostProfiles(
        gpu_requirements(swapped.root),
        scripted_gpu_host(swapped.root, gpus=(a10g, A100), torch_order=(1, 0)),
    )
    probed = swapped_host.probed
    check(
        "FTF-0705-F1: on a fastest-first machine FTF-0705 qualifies the A100 (PCI 1), never the "
        f"A10G (got {getattr(probed, 'qualified_device_indices', getattr(probed, 'code', None))})",
        isinstance(probed, SupportedNvidiaProfile) and probed.qualified_device_indices == (1,),
    )
    truthful = {"0": probe_verdict(a10g), "1": probe_verdict(A100)}
    done = None
    try:
        done = on_gpu(swapped, swapped_host, 1, truthful)
    except Exception as raised:  # noqa: BLE001
        check(f"FTF-0705-F1: certifier case ran (got {getattr(raised, "code", raised)!r})", False)
    check(
        "FTF-0705-F1: the certifier case runs on the A100, GPU 1, never the A10G",
        done is not None
        and done.receipt.get("gpu_indices") == [1]
        and env_of(record / "trainer-env").get("CUDA_VISIBLE_DEVICES") == "1",
    )
    # A lease on the A10G, which FTF-0705 did not qualify, has no profile: nothing runs on it.
    unqualified = fix.build()
    unqualified_host = HostProfiles(
        gpu_requirements(unqualified.root),
        scripted_gpu_host(unqualified.root, gpus=(a10g, A100), torch_order=(1, 0)),
    )
    exc = expect(
        "FTF-0705-F1: a lease on the unqualified A10G",
        lambda: on_gpu(unqualified, unqualified_host, 0, truthful),
        "profile_missing",
    )
    never_launched("FTF-0705-F1: a lease on the unqualified A10G", unqualified, exc, "prepare")
    check(
        "FTF-0705-F1: the profile was asked for exactly the leased A10G",
        unqualified_host.asked == [(live.WORKER, gpu_uuid(0))] and nothing_left(unqualified),
    )
    # A torch probe whose report does not say PCI bus order (a probe that did not pin it) is no
    # qualification, so no SUPPORTED profile exists for the GPU: blocked, nothing launched.
    unpinned = fix.build()
    unpinned_host = HostProfiles(
        gpu_requirements(unpinned.root),
        scripted_gpu_host(unpinned.root, recorded_order="FASTEST_FIRST"),
    )
    check(
        "FTF-0705-F1: FTF-0705 does not qualify a probe report not in PCI bus order",
        not isinstance(unpinned_host.probed, SupportedNvidiaProfile),
    )
    exc = expect(
        "FTF-0705-F1: a probe report not in PCI bus order",
        lambda: on_gpu(unpinned, unpinned_host, 0, {"0": probe_verdict(A100)}),
        "profile_missing",
    )
    never_launched("FTF-0705-F1: unpinned order", unpinned, exc, "prepare")
    check("FTF-0705-F1: unpinned order left no job directory", nothing_left(unpinned))

    # One qualified A100 at index 0, leased and observed by the probe: completed on cuda, GPU 0.
    one = fix.build()
    one_host = HostProfiles(gpu_requirements(one.root), scripted_gpu_host(one.root))
    done = on_gpu(one, one_host, 0, {"0": probe_verdict(A100)})
    check(
        "cuda on a SUPPORTED profile whose leased GPU the probe observed runs on cuda",
        isinstance(one_host.probed, SupportedNvidiaProfile)
        and done.result.get("status") == "COMPLETED"
        and done.receipt.get("device") == "cuda"
        and done.receipt.get("gpu_indices") == [0]
        and done.receipt.get("status") == "completed",
    )
    check(
        "prepare and run each read the stored profile for this worker's leased GPU",
        one_host.asked == [(live.WORKER, gpu_uuid(0))] * 2,
    )
    trainer_env = env_of(record / "trainer-env")
    check("the gpu trainer sees exactly GPU 0", trainer_env.get("CUDA_VISIBLE_DEVICES") == "0")
    check(
        "the device probe runs as `-I device_probe.py`",
        (record / "probe-argv").read_text().splitlines() == ["-I", str(sv.DEVICE_PROBE)],
    )
    probe_env = env_of(record / "probe-env")
    check(
        "the device probe runs in the trainer's exact environment",
        probe_env == trainer_env and probe_env.get("CUDA_VISIBLE_DEVICES") == "0",
    )

    # (b) GPU 0 is 16 GiB, GPU 1 is 80 GiB, the job needs 24 GiB: FTF-0705 qualifies (1,).
    two_gpus = (a10g, A100)
    two = fix.build()
    two_host = HostProfiles(gpu_requirements(two.root), scripted_gpu_host(two.root, gpus=two_gpus))
    probed = two_host.probed
    check(
        "the two-GPU host qualifies only GPU 1",
        isinstance(probed, SupportedNvidiaProfile) and probed.qualified_device_indices == (1,),
    )
    done = on_gpu(two, two_host, 1, truthful)
    check(
        "(b) the trainer sees only the qualified GPU 1, never GPU 0",
        env_of(record / "trainer-env").get("CUDA_VISIBLE_DEVICES") == "1",
    )
    check(
        "(b) the receipt names the qualified GPU",
        done.receipt.get("device") == "cuda" and done.receipt.get("gpu_indices") == [1],
    )
    # Two qualified A100s: a job runs on the ONE GPU its lease names (FTF-R003-P4), whichever of
    # the two that is; the other is never exposed to it.
    for leased in (0, 1):
        pair = fix.build()
        pair_host = HostProfiles(
            gpu_requirements(pair.root), scripted_gpu_host(pair.root, gpus=(A100, A100))
        )
        probed = pair_host.probed
        check(
            "the 2xA100 host qualifies both GPUs",
            isinstance(probed, SupportedNvidiaProfile)
            and probed.qualified_device_indices == (0, 1),
        )
        done = on_gpu(
            pair,
            pair_host,
            leased,
            {"0": probe_verdict(A100), "1": probe_verdict(A100), "0,1": probe_verdict(A100, A100)},
        )
        pair_env = env_of(record / "trainer-env")
        check(
            f"2xA100, lease on GPU {leased}: the trainer sees that GPU only, in PCI bus numbering",
            pair_env.get("CUDA_VISIBLE_DEVICES") == str(leased)
            and pair_env.get("CUDA_DEVICE_ORDER") == "PCI_BUS_ID",
        )
        check(
            f"2xA100, lease on GPU {leased}: the receipt names that GPU only",
            done.receipt.get("device") == "cuda" and done.receipt.get("gpu_indices") == [leased],
        )
    # The supervisor itself, given both qualified A100s: the trainer sees both, in order, and
    # the receipt names both.
    fresh()
    _case, both, both_job = compiled_job()
    receipt = supervise(
        both,
        both_job,
        gpu_host_interpreter(
            record, both_job / "output", {"0,1": probe_verdict(A100, A100)}, source
        ),
        device="cuda",
        gpus=(ONE_A100[0], dataclasses.replace(ONE_A100[0], index=1)),
    )
    pair_env = env_of(record / "trainer-env")
    check(
        "2xA100: the trainer sees both qualified GPUs, in order, in PCI bus numbering",
        pair_env.get("CUDA_VISIBLE_DEVICES") == "0,1"
        and pair_env.get("CUDA_DEVICE_ORDER") == "PCI_BUS_ID",
    )
    check(
        "2xA100: the receipt names both GPUs",
        receipt.device == "cuda" and receipt.gpu_indices == (0, 1),
    )

    # (b') the environment exposes the 16 GiB card under the leased, qualified index: blocked.
    wrong = fix.build()
    wrong_host = HostProfiles(
        gpu_requirements(wrong.root), scripted_gpu_host(wrong.root, gpus=two_gpus)
    )
    exc = expect(
        "(b) the probe observes an unqualified card",
        lambda: on_gpu(wrong, wrong_host, 1, {"1": probe_verdict(a10g)}),
        "gpu_unavailable",
        "trainer_environment_sees_other_gpus",
    )
    never_launched("(b) an unqualified card", wrong, exc, "run")

    # (a) a scripted SUPPORTED profile, the REAL interpreter and the real pinned torch on this
    # CPU-only box: the probe sees no CUDA device, so the run is blocked, never a cuda receipt.
    real = fix.build()
    real_host = HostProfiles(gpu_requirements(real.root), scripted_gpu_host(real.root))
    exc = expect(
        "(a) real interpreter on a host with no CUDA device behind the scripted facts",
        lambda: on_gpu(real, real_host, 0, {}, interpreter=sys.executable),
        "gpu_unavailable",
        "trainer_environment_has_no_cuda_device",
    )
    never_launched("(a) a CPU fallback", real, exc, "run")
    check(
        "(a) a CPU fallback launched no trainer",
        not (real.root / real.config.config_sha256 / "run" / "axolotl.log").exists(),
    )

    # The supervisor's own device rules.
    case, compiled, job = compiled_job()
    for label, kind, gpus in (
        ("cuda without qualified GPUs", "cuda", ()),
        ("cpu with GPUs", "cpu", ONE_A100),
        ("the same GPU twice", "cuda", ONE_A100 * 2),
    ):
        expect(
            f"device rule: {label}",
            lambda d=kind, g=gpus: supervise(  # type: ignore[misc]
                compiled, job, interpreter("exit 1\n"), device=d, gpus=g
            ),
            "device_invalid",
            "cuda_runs_on_its_qualified_gpus_and_cpu_on_none",
        )
    cpu_record = Path(tempfile.mkdtemp(prefix="ftfr003-cpu-"))
    expect(
        "the cpu device runs no device probe",
        lambda: supervise(
            compiled, job, gpu_host_interpreter(cpu_record, job / "output", {}), device="cpu"
        ),
        "child_failed",
    )
    check("cpu: no probe child", not (cpu_record / "probe-argv").exists())
    check("cpu: the trainer launched", (cpu_record / "launched").exists())

    # Probe verdicts, one at a time (the stand-in trainer exits 1: `child_failed` means the probe
    # accepted the device and the trainer was launched).
    gib80 = 80 * t5.GIB
    tolerance = int(gib80 * sv.GPU_MEMORY_TOLERANCE)

    def verdict(text: str, code: int = 0) -> str:
        report = Path(tempfile.mkdtemp(prefix="ftfr003-pv-")) / "verdict"
        report.write_text(text)
        return interpreter(
            f'if [ "$2" = "-m" ]; then touch {cpu_record}/probed-launch; exit 1; fi\n'
            f"cat {report}\nexit {code}\n"
        )

    def seen(**over: Any) -> str:
        return json.dumps(
            {
                "cuda_available": True,
                "devices": [{"name": A100[0], "total_memory": gib80, **over}],
            }
        )

    accepted = (
        ("exactly the qualified GPU", seen() + "\n"),
        ("memory at +10%", seen(total_memory=gib80 + tolerance) + "\n"),
        ("memory at -10%", seen(total_memory=gib80 - tolerance) + "\n"),
        ("the last verdict line counts", probe_verdict() + "\n" + seen() + "\n"),
        ("log lines around the verdict", "warming up\n" + seen() + "\ndone\n"),
    )
    for label, text in accepted:
        expect(
            f"probe accepted: {label}",
            lambda t=text: supervise(  # type: ignore[misc]
                compiled, job, verdict(t), device="cuda", gpus=ONE_A100
            ),
            "child_failed",
        )
    refused = (
        ("probe exits non-zero", seen() + "\n", 1, "device_probe_gave_no_verdict"),
        ("probe prints nothing", "", 0, "device_probe_gave_no_verdict"),
        ("verdict is not JSON", "{not json\n", 0, "device_probe_gave_no_verdict"),
        ("verdict is a list", "[1]\n", 0, "device_probe_gave_no_verdict"),
        (
            "no CUDA (a CPU fallback)",
            probe_verdict(available=False) + "\n",
            0,
            "trainer_environment_has_no_cuda_device",
        ),
        (
            "cuda_available not a boolean",
            json.dumps({"cuda_available": "true", "devices": []}) + "\n",
            0,
            "trainer_environment_has_no_cuda_device",
        ),
        (
            "devices not a list",
            json.dumps({"cuda_available": True, "devices": {}}) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
        ("no device visible", probe_verdict() + "\n", 0, "trainer_environment_sees_other_gpus"),
        (
            "an extra device visible",
            probe_verdict(A100, A100) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
        (
            "another card",
            probe_verdict(("NVIDIA A10G", 80)) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
        (
            "memory beyond +10%",
            seen(total_memory=gib80 + tolerance + 1) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
        (
            "memory beyond -10%",
            seen(total_memory=gib80 - tolerance - 1) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
        (
            "memory not an integer",
            seen(total_memory=float(gib80)) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
        (
            "a device that is not an object",
            json.dumps({"cuda_available": True, "devices": [A100[0]]}) + "\n",
            0,
            "trainer_environment_sees_other_gpus",
        ),
    )
    for label, text, code, reason in refused:
        (cpu_record / "probed-launch").unlink(missing_ok=True)
        exc = expect(
            f"probe refused: {label}",
            lambda t=text, c=code: supervise(  # type: ignore[misc]
                compiled, job, verdict(t, c), device="cuda", gpus=ONE_A100
            ),
            "gpu_unavailable",
            reason,
        )
        check(f"probe refused ({label}): blocked", getattr(exc, "state", None) == "blocked")
        check(f"probe refused ({label}): no launch", not (cpu_record / "probed-launch").exists())
    # A verdict an earlier probe left behind is never read as this one's.
    (job / "run").mkdir(parents=True, exist_ok=True)
    (job / "run" / "device_probe.log").write_text(seen() + "\n")
    expect(
        "a stale probe verdict",
        lambda: supervise(compiled, job, verdict(""), device="cuda", gpus=ONE_A100),
        "gpu_unavailable",
        "device_probe_gave_no_verdict",
    )
    saved = sv.DEVICE_PROBE_SECONDS
    sv.DEVICE_PROBE_SECONDS = 1  # type: ignore[misc]
    try:
        hangs = interpreter(f'if [ "$2" = "-m" ]; then touch {cpu_record}/hung; fi\nsleep 30\n')
        expect(
            "a probe that hangs",
            lambda: supervise(compiled, job, hangs, device="cuda", gpus=ONE_A100),
            "gpu_unavailable",
            "device_probe_timed_out",
        )
        check("a hung probe launched no trainer", not (cpu_record / "hung").exists())
    finally:
        sv.DEVICE_PROBE_SECONDS = saved  # type: ignore[misc]


def device_probe_main(available: bool, devices: list[tuple[str, int]]) -> tuple[int, Any]:
    """`device_probe.main` against a stand-in torch exposing `devices` (name, total bytes)."""
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(  # type: ignore[attr-defined]
        is_available=lambda: available,
        device_count=lambda: len(devices),
        get_device_properties=lambda i: types.SimpleNamespace(
            name=devices[i][0], total_memory=devices[i][1]
        ),
    )
    stdout = io.StringIO()
    with (
        unittest.mock.patch.dict(sys.modules, {"torch": torch}),
        contextlib.redirect_stdout(stdout),
    ):
        code = device_probe.main()
    return code, json.loads(stdout.getvalue())


def device_probe_suite() -> None:
    """The probe child reports what the trainer's environment exposes, device by device."""
    code, report = device_probe_main(True, [("GPU-A", 5), ("GPU-B", 7)])
    check(
        "device probe: every visible device, in order, with its name and total memory",
        code == 0
        and report
        == {
            "cuda_available": True,
            "devices": [
                {"name": "GPU-A", "total_memory": 5},
                {"name": "GPU-B", "total_memory": 7},
            ],
        },
    )
    code, report = device_probe_main(False, [("GPU-A", 5)])
    check(
        "device probe: no CUDA means no devices are listed",
        code == 0 and report == {"cuda_available": False, "devices": []},
    )


def group_kill_suite() -> None:
    """(2) A trainer that exits 0 leaving a same-group background child: the child is killed when
    the trainer exits, so it can never rewrite the adapter after publication."""
    case, compiled, job = compiled_job()
    out = job / "output"
    record = Path(tempfile.mkdtemp(prefix="ftfr003-grp-"))
    source = synthetic_output(Path(tempfile.mkdtemp(prefix="ftfr003-syn-")) / "output")
    report = record / "load.json"
    report.write_text(json.dumps(GOOD_LOAD) + "\n")
    lingering = interpreter(
        f'if [ "$2" = "-m" ]; then cp -r {source} {out}\n'
        f"  ( while [ ! -f {job}/publication.json ]; do sleep 0.05; done\n"
        f"    printf rewritten > {out}/adapter_model.safetensors; touch {record}/rewrote ) &\n"
        f"  exit 0\nfi\ncat {report}\nexit 0\n"
    )
    receipt = supervise(compiled, job, lingering)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not (record / "rewrote").exists():
        time.sleep(0.1)
    published = {name: digest for name, _size, digest in receipt.artifact.files}
    check(
        "a same-group child left by the trainer never rewrites the published adapter",
        not (record / "rewrote").exists()
        and published["adapter_model.safetensors"] == sha(out / "adapter_model.safetensors"),
    )


def boundary_fetch_suite() -> None:
    """(3) `training-job prepare`'s base-artifact fetch defaults to the boundary-routed transport
    on `training`: with a private boundary configured, an object store that is not a declared
    `training` endpoint is refused, and a declared one is reached through the boundary.

    Refused: through the live command, its fetch seam left as the worker ships it. Routed: the
    boundary manifest declares the training object store on plain http at a private address; the
    declared store is reached through `prepare_job` itself -- the function the command calls and
    the owner of the fetch default -- with the connection policy the old stage was given, and
    `training-job run` then runs on the directory it prepared. (Since FTF-R003-P5c the command
    derives the declared endpoint's policy itself: tests/tasks/test_ftf_r003_p5c.py.)"""
    import uuid

    import packages.security.privacy_boundary as pb
    from packages.security.url_policy import ConnectionPolicy

    manifest = ROOT / "infra" / "policies" / "private_data_plane.yaml"
    routed: list[tuple[str, str]] = []

    class Response:
        def __init__(self, answer: Any) -> None:
            self.status = answer.status
            self.reason = "OK"
            self.msg = email.message.Message()
            for key, value in answer.headers.items():
                self.msg[key] = value
            self._body = io.BytesIO(answer.body)
            self.length = len(answer.body)

        def read(self, amt: int | None = None) -> bytes:
            data = self._body.read(amt)
            self.length -= len(data)
            return data

        def close(self) -> None:
            pass

    # The default itself: the command hands `prepare_job` no fetch of its own, and
    # `prepare_job`'s default is base-artifact loading's boundary-routed transport.
    check(
        "boundary: the command's base-artifact fetch is prepare_job's own default, the "
        "boundary-routed transport",
        cli.ARTIFACT_FETCH is None
        and inspect.signature(tp.prepare_job).parameters["fetch"].default is bal._fetch_in_boundary
        and inspect.signature(bal.load_base_artifact).parameters["fetch"].default
        is bal._fetch_in_boundary,
    )

    def command(case: fix.Case, store: live.Store) -> tuple[int, dict[str, Any]]:
        # `training-job prepare` with `ARTIFACT_FETCH` left at None: the default transport is
        # what is under test. `live.prepare_command` always swaps the fixture's object store in,
        # so the command is driven here with the helper's other seams and not that one. The
        # store is named on https, port 443 -- the shape the command's own connection policy
        # takes -- so the refusal is the boundary's, not the policy's.
        environment = live.storage_environment()
        environment[ENV_VARS["scheme"]] = "https"
        environment[ENV_VARS["port"]] = "443"
        flags = {
            "--organization-id": live.ORG,
            "--project-id": live.PROJECT,
            "--experiment-id": live.EXPERIMENT,
            "--job-id": live.JOB,
            "--lease-id": live.LEASE,
            "--holder-ref": live.HOLDER,
            "--worker-id": live.WORKER,
            "--artifact-bucket": fix.fx.CONNECTION.expected_bucket,
            "--tenant-key-prefix": fix.fx.CONNECTION.tenant_key_prefix,
            "--device": "cpu",
            "--work-dir": str(case.root),
        }
        patches = live._seams(store, live.KEY, None, live.DEVICE_UUID)
        patches["JOB_SOURCE"] = lambda environ, org: live.Source(case)
        return live._command(
            ["training-job", "prepare"] + [x for pair in flags.items() for x in pair],
            patches,
            environment,
        )

    def prepared_through(case: fix.Case, store: live.Store, connection: Any) -> tp.PrepareOutcome:
        # No `fetch=`: prepare_job's own default is under test.
        return tp.prepare_job(
            tp.PrepareRequest(
                organization_id=uuid.UUID(live.ORG),
                project_id=live.PROJECT,
                experiment_id=live.EXPERIMENT,
                job_id=live.JOB,
                lease_id=live.LEASE,
                holder_ref=live.HOLDER,
                worker_id=live.WORKER,
                workspace_root=case.root,
                device="cpu",
            ),
            server_key=live.KEY,
            store=store,
            source=lambda: live.Source(case),
            connection=lambda: connection,
            leased_device_uuid=lambda: live.DEVICE_UUID,
            profiles=lambda: None,
            # Plain http, as the boundary manifest declares the training object store.
            policy=ConnectionPolicy(
                name="ftfr003-f1",
                allowed_schemes=frozenset({"http"}),
                allowed_ports=frozenset({8333}),
            ),
        )

    os.environ["SOVRA_PRIVATE_BOUNDARY"] = str(manifest)
    pb._RUNTIME.clear()
    try:
        outside = fix.build()
        store = live.Store()
        events_before = len(pb.refusal_events())
        with unittest.mock.patch.object(pb, "_open", side_effect=AssertionError("socket")):
            code, printed = command(outside, store)
        events = pb.refusal_events()[events_before:]
        # FTF-H027-P4c (Control-plane ruling): base-artifact loading reports a boundary
        # refusal as its own coded failure, artifact_location_denied, never a raw transport
        # error; `_open` above still proves no socket was attempted.
        check(
            "boundary: an object store that is not a declared training endpoint is refused "
            f"by the boundary, before any socket or beat (got exit {code}, {printed}, {events})",
            cli.ARTIFACT_FETCH is None
            and code == cli.EXIT_BLOCKED
            and printed
            == {
                "status": "BLOCKED",
                "code": "artifact_location_denied",
                "reason": "outside_the_connection_policy",
            }
            and len(events) == 1
            and events[0][0] == "training"
            and store.beats == [],
        )
        check("boundary: the refused job left nothing behind", nothing_left(outside))
        # The same undeclared store through prepare_job's default, under the http policy.
        undeclared = fix.build()
        with unittest.mock.patch.object(pb, "_open", side_effect=AssertionError("socket")):
            refused = prepared_through(undeclared, live.Store(), fix.fx.CONNECTION)
        check(
            "boundary: prepare_job's default fetch refuses an undeclared store "
            f"(got {refused.to_dict()})",
            (refused.status, refused.code, refused.reason)
            == ("BLOCKED", "artifact_location_denied", "outside_the_connection_policy")
            and nothing_left(undeclared),
        )
        inside = fix.build()

        def through_boundary(
            url: str,
            endpoint: Any,
            method: str,
            headers: Any,
            body: Any,
            timeout: float,
            caller_policy: Any = None,
            deadline: Any = None,  # FTF-H027-P4c-B: the boundary keeps a caller's total deadline
        ) -> Any:
            routed.append((endpoint.name, url))
            answer = inside.store.fetch(url, None, method=method, headers=headers, body=body)
            return types.SimpleNamespace(close=lambda: None), Response(answer)

        declared = dataclasses.replace(
            fix.fx.CONNECTION,
            endpoint=dataclasses.replace(fix.fx.CONNECTION.endpoint, host="127.0.0.1"),
        )
        store = live.Store()
        with unittest.mock.patch.object(pb, "_open", through_boundary):
            reached = prepared_through(inside, store, declared)
        check(
            "boundary: a declared training endpoint is reached and the job is prepared "
            f"(got {reached.to_dict()})",
            reached.status == "PREPARED" and bool(reached.inputs_sha256),
        )
        check(
            "boundary: every base-artifact request went through the boundary's training "
            "object store",
            bool(routed) and {name for name, _url in routed} == {"object-store"},
        )
        # ... and the job runs on: `training-job run` takes the directory it prepared.
        code, result = live.run_command(
            str(reached.job_directory),
            str(reached.inputs_sha256),
            store=store,
            interpreter=interpreter("exit 1\n"),
        )
        check(
            "boundary: the job prepared through the boundary runs on to its trainer "
            f"(got exit {code}, {result})",
            code == cli.EXIT_BLOCKED
            and (result.get("status"), result.get("code")) == ("FAILED", "child_failed"),
        )
    finally:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


def main() -> None:
    logging.disable(logging.CRITICAL)
    preflight_suite()
    supervisor_suite()
    outputs_suite()
    lock_suite()
    synthetic_lock_suite()
    load_check_suite()
    stage_suite()
    advisory_suite()
    review_suite()
    try:
        gpu_dispatch_suite()
    finally:
        # A refusal raised later in the suite must not hide the checks already recorded.
        if FAILURES:
            print("\n".join(FAILURES))
    device_probe_suite()
    group_kill_suite()
    boundary_fetch_suite()
    for line in BLOCKED:
        print(line)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} Axolotl supervisor: all checks passed ({len(BLOCKED)} BLOCKED_EXTERNAL above)")


if __name__ == "__main__":
    main()
