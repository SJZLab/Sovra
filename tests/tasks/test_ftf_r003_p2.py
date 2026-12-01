#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P2 -- Axolotl supervisor, component lock and training-run stage (needs the extra).

The acceptance run is REAL: `run_training_job` runs the FTF-0705 environment preflight on the real
host, FTF-0706/0707 on a tiny real Llama served by the FTF-0706 bucket, the FTF-R003-P1 compiler,
then the pinned Axolotl 0.21.1 in a supervised child on CPU (the explicit `cpu_proof` profile),
verifies the checkpoints, loads the produced adapter back and publishes hashes.

Failure paths that need a misbehaving trainer (a non-zero exit, a kill, a hang, an exit 0 with a
missing or partial output) use small executable stand-ins for the INTERPRETER the supervisor
launches -- isolated fault tests of the supervisor's own handling (Section 75.1 allows test
doubles there); they never stand in for the real-run evidence above.

Acceptance (P2 part): "Run pinned CLI/package in isolated ... worker, disable telemetry/external
callbacks and preserve leases/budgets/hash publication." Negative (P2 part): "Reject shell/config
URL injection, remote model download, final data mount, ... partial checkpoint and child-process
exit reported as completed artifact."

BLOCKED_EXTERNAL (reported loudly, never a pass): the GPU worker profile -- on a host without a
supported NVIDIA profile, `gpu_unavailable` is asserted and the GPU run itself is reported as
BLOCKED_EXTERNAL.

Run: uv sync --all-packages --extra axolotl && uv run --no-sync python3 \
tests/tasks/test_ftf_r003_p2.py
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ftf_r003_fixture as fix  # noqa: E402

ROOT = fix.ROOT
from scripts.architecture_lock import (  # noqa: E402
    COMPONENT_LOCK_SCHEMA_PATH,
    load_json,
    validate_instance,
)
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import training_run as tr  # noqa: E402
from workers.training.adapters.axolotl_adapter import component_lock as lock  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    EnvironmentRequirements,
    SupportedNvidiaProfile,
    validate_nvidia_environment,
)

FAILURES: list[str] = []
BLOCKED: list[str] = []
CID = "FTF-R003-P2"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def requirements(root: Path) -> EnvironmentRequirements:
    return EnvironmentRequirements(
        min_gpu_vram_gb=1,
        require_bf16=False,
        storage_path=str(root),
        min_free_storage_bytes=1,
        object_store=None,
    )


def run(case: fix.Case, profile: str = "cpu_proof", **over: Any) -> tr.TrainingRun:
    kwargs: dict[str, Any] = {
        "profile": profile,
        "environment": requirements(case.root),
        "connection": fix.fx.CONNECTION,
        "workspace_root": case.root,
        "mount_datasets": fix.mount,
        "splits_of": lambda _m: case.splits(),
        "fetch": case.store.fetch,
    }
    kwargs.update(over)
    return tr.run_training_job(case.config, case.artifact, **kwargs)


def expect(label: str, action: Callable[[], object], code: str) -> Exception | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got})", got == code)
        return exc
    check(f"{label}: {code} (got no refusal)", False)
    return None


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- a real run ----------------------------------------------------------------------------------

REAL: dict[str, Any] = {}


def acceptance_suite() -> None:
    case = fix.build()
    os.environ["HTTPS_PROXY"] = "http://proxy.invalid:3128"  # never reaches the trainer
    os.environ["HF_TOKEN"] = "hf_worker_secret"
    temporaries = set(Path(tempfile.gettempdir()).glob("sovra-axl-*"))
    started = time.monotonic()
    try:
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
        "private TMPDIR removed",
        set(Path(tempfile.gettempdir()).glob("sovra-axl-*")) == temporaries,
    )
    REAL["output"] = Path(tempfile.mkdtemp(prefix="ftfr003-out-")) / "output"
    shutil.copytree(job / "output", REAL["output"])
    REAL["case"] = case


# -- preflight order on the real stage -----------------------------------------------------------


def preflight_suite() -> None:
    case = fix.build()
    probed = validate_nvidia_environment(requirements(case.root))
    if isinstance(probed, SupportedNvidiaProfile):
        BLOCKED.append("BLOCKED_EXTERNAL: GPU host present; gpu-profile run not covered by P2")
    else:
        exc = expect(
            "gpu profile without a supported NVIDIA profile",
            lambda: run(case, "gpu"),
            "gpu_unavailable",
        )
        check("gpu_unavailable is state blocked", getattr(exc, "state", None) == "blocked")
        check(
            "nothing prepared or mounted before the GPU refusal",
            not (case.root / case.config.config_sha256).exists(),
        )
        BLOCKED.append(
            "BLOCKED_EXTERNAL: isolated GPU worker run -- needs a host with a supported NVIDIA "
            "profile (FTF-0705 SUPPORTED); this host reports "
            f"{getattr(probed, 'code', 'blocked')}"
        )
    expect("unknown profile", lambda: run(case, "tpu"), "profile_invalid")
    bf16 = fix.build(dtype="bf16")
    expect("cpu proof in bf16", lambda: run(bf16), "cpu_proof_not_eligible")
    check("bf16 refusal before any load", not (bf16.root / bf16.config.config_sha256).exists())
    qlora = fix.build(method="qlora")
    expect("cpu proof with qlora", lambda: run(qlora), "cpu_proof_not_eligible")

    big = fix.build()
    saved = tr.CPU_PROOF_MAX_PARAMETERS
    tr.CPU_PROOF_MAX_PARAMETERS = 100  # type: ignore[misc]
    try:
        expect(
            "base model larger than the CPU proof bound", lambda: run(big), "cpu_proof_not_eligible"
        )
    finally:
        tr.CPU_PROOF_MAX_PARAMETERS = saved  # type: ignore[misc]
    job = big.root / big.config.config_sha256
    check("too-large refusal leaves no mounted data", not (job / "data").exists())

    # FTF-0706 refuses remote code before any mount (the stage never reaches the trainer).
    files = fix.model_files()
    config = json.loads(files["config.json"])
    config["auto_map"] = {"AutoModelForCausalLM": "evil.Model"}
    files["config.json"] = json.dumps(config).encode()
    remote = fix.build(files=files)
    mounts: list[Path] = []

    def counting_mount(path: Path) -> str:
        mounts.append(path)
        return fix.mount(path)

    exc = expect(
        "remote code in the base artifact",
        lambda: run(remote, mount_datasets=counting_mount),
        "remote_code_not_allowed",
    )
    check(
        "remote code refused before any mount",
        mounts == [] and isinstance(exc, bal.BaseArtifactLoadError),
    )

    final = fix.build()
    final_splits = [
        cc.DatasetSplit("train", fix.TRAIN_SHA, final.train),
        cc.DatasetSplit("final_qualification", fix.VALIDATION_SHA, final.validation),
    ]
    expect(
        "final qualification split",
        lambda: run(final, splits_of=lambda _m: final_splits),
        "final_data_refused",
    )
    job = final.root / final.config.config_sha256
    check("final-data refusal: mounted data removed", not (job / "data").exists())
    check("final-data refusal: no trainer launched", not (job / "run").exists())


# -- the supervisor against misbehaving children -------------------------------------------------


def compiled_job() -> tuple[fix.Case, cc.CompiledAxolotlInputs, Path]:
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
        splits=case.splits(),
    )
    return case, compiled, prepared.job_directory


def interpreter(body: str) -> str:
    """An executable stand-in for the interpreter, receiving the supervisor's exact argv."""
    path = Path(tempfile.mkdtemp(prefix="ftfr003-interp-")) / "python"
    # The real preflight child (FTF-R003-P3) runs before the trainer launch; pass it through.
    passthrough = f'case "$2" in *preflight_step.py) exec {sys.executable} "$@";; esac\n'
    path.write_text("#!/bin/bash\n" + passthrough + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def supervise(
    compiled: cc.CompiledAxolotlInputs, job: Path, interp: str, seconds: float = 120, **over: Any
) -> sv.EngineRunReceipt:
    return sv.supervise_axolotl_run(
        compiled,
        job_directory=job,
        device="cpu",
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
        f"ls -A > {record}/ls\nmkdir -p {out}\nexit 3\n"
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
    check("private HOME under the job", env.get("HOME", "").startswith(str(job / "run")))
    check("TMPDIR short (AF_UNIX limit)", len(env.get("TMPDIR", "x" * 200)) < 40)
    check(
        "child cwd is the empty run/cwd",
        (record / "cwd").read_text().strip() == str(job / "run" / "cwd")
        and (record / "ls").read_text() == "",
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
        lambda: supervise(compiled, job, hang, 75),
        "time_limit_exceeded",
    )
    check("budget enforced promptly", time.monotonic() - started < 120)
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

    # Exit 0 with a real run's complete output, but an adapter that changes nothing / is corrupt:
    # the load-back child (the real interpreter) refuses to publish it.
    real_python = sys.executable

    def copying(source: Path) -> str:
        return interpreter(
            f'if [ "$2" = "-m" ]; then cp -r {source} {out}; exit 0; fi\n'
            f'exec {real_python} "$@"\n'
        )

    zeroed = Path(tempfile.mkdtemp(prefix="ftfr003-zero-")) / "output"
    shutil.copytree(REAL["output"], zeroed)
    from safetensors.torch import load_file, save_file

    weights = load_file(zeroed / "adapter_model.safetensors")
    save_file(
        {k: v * 0 if "lora_B" in k else v for k, v in weights.items()},
        str(zeroed / "adapter_model.safetensors"),
    )
    expect(
        "adapter that changes nothing",
        lambda: supervise(compiled, job, copying(zeroed)),
        "artifact_not_updated",
    )
    corrupt = Path(tempfile.mkdtemp(prefix="ftfr003-bad-")) / "output"
    shutil.copytree(REAL["output"], corrupt)
    (corrupt / "adapter_model.safetensors").write_bytes(b"not safetensors")
    expect(
        "adapter that does not load",
        lambda: supervise(compiled, job, copying(corrupt)),
        "artifact_load_failed",
    )
    good = supervise(compiled, job, copying(REAL["output"]))
    check(
        "the same path with a real complete output publishes",
        good.status == "completed" and (job / "publication.json").is_file(),
    )

    # Refusals before any launch (the recorder would leave a trace if launched).
    shutil.rmtree(out)
    (job / "publication.json").unlink()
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
    original = compiled.config_path.read_bytes()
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
        shutil.copytree(REAL["output"], target)
        edit(target)
        return target

    checkpoints, step, loss = sv.verify_run_outputs(REAL["output"])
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

    site = Path(str(lock._installed_distribution().locate_file("")))
    planted = site / "axolotl" / "planted_by_test.py"
    planted.write_text("x = 1\n")
    try:
        expect(
            "unrecorded file in the installed package",
            lock.verify_installed_axolotl_lock,
            "component_lock_mismatch",
        )
    finally:
        planted.unlink()
    target = site / "axolotl" / "__init__.py"
    before = target.read_bytes()
    target.write_bytes(before + b"\n# tampered\n")
    try:
        expect(
            "installed file differs from RECORD",
            lock.verify_installed_axolotl_lock,
            "component_lock_mismatch",
        )
    finally:
        target.write_bytes(before)
    check("installed package restored", lock.verify_installed_axolotl_lock() == verified)


def main() -> None:
    logging.disable(logging.CRITICAL)
    acceptance_suite()
    preflight_suite()
    supervisor_suite()
    outputs_suite()
    lock_suite()
    for line in BLOCKED:
        print(line)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} Axolotl supervisor: all checks passed ({len(BLOCKED)} BLOCKED_EXTERNAL above)")


if __name__ == "__main__":
    main()
