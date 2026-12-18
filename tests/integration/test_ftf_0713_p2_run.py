#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="misc,attr-defined,arg-type,union-attr,index"
"""FTF-0713-P2 -- the checkpoint hash manifest through `training-job run` on the real stores:
PostgreSQL 16 as the restricted `sovra_app` role, the dataset bytes in the live SeaweedFS bucket
(`--object-store seaweedfs`, the CI job `training-prepare-integration`), the base artifact fetched
by the command's own production fetch inside the enforced private boundary, and the real pinned
Axolotl on CPU. Both commands are started through the worker's own entry point
(`workers.training.__main__.main`), with the world, the experiment, the leases and the commands of
tests/integration/test_ftf_r003_p5b_prepare_run.py (its `Live`), on an experiment that
checkpoints every 4 steps.

  - L1 prepare then run: COMPLETED. The printed receipt's `manifest_sha256` is the sha256 the
    publication's `manifest` records for itself and the one computed from its content; its
    `base_manifest_sha256` is the base manifest the compile recorded and the manifest's model
    section names. Every published checkpoint is `full_resume_eligible` with no reason; the final
    artifact is `adapter_only`, never eligible. The manifest's data section lists the train and
    validation files only (Law 12). The trainer trained on exactly the compiled rows (A4): the
    manifest's train row count is the split's served count, the trainer's own train dataset
    (the preflight child's `train_rows`) holds that many rows, and the run's global step, the
    trainer state's and its `max_steps` are Axolotl's ceil(rows x epochs / (micro batch x
    accumulation)) from the compiled config, whose three values must be the experiment's own, the
    trainer state reporting that micro batch.
  - A5: L2 and L3 run whenever L1 left a completed first run with checkpoint 4, whatever else L1
    judged; when it left none, each section that could not run is reported as a failure naming
    it, so a red L1 never hides the checks that did not run.
  - L3 refusals, each on a fresh "killed right after checkpoint 4" state (every later checkpoint
    and the final adapter deleted) under a fresh lease, with the publication and its manifest
    re-recorded consistently so that ONLY eligibility can refuse (the files re-hash to the
    publication, the manifest hashes to itself): checkpoint 4 without `optimizer.pt`
    (`optimizer_state_missing`), without `rng_state.pth` (`rng_state_missing`), a publication with
    no manifest (`manifest_absent`), and checkpoint 4 without `optimizer.pt` whose manifest entry
    was edited to say eligible (`manifest_inconsistent`: the manifest cannot vouch for a file that
    is not there). Each: `resume_incompatible` with that reason, no trainer recorded for the lease
    (nothing launched), the job's files exactly as they were.
  - L2 the positive resume, on a fresh kill-at-4 state under a fresh lease: COMPLETED from step 4,
    generation 2, the uninterrupted run's later losses reproduced within FTF-R003-P3's tolerance,
    the new receipt carrying the NEW publication's manifest hash, its supervised children recorded
    for its own lease (one row per child process group, FTF-0802-F1), the lease's heartbeat states seen in order `starting` then `running` (the contract's
    states have no `completed`: the run sends no beat after it returns, and none arrives across
    one more interval), and the publication complete again (ALREADY_PUBLISHED).

Requires SOVRA_DATABASE_URL (migration-owner role) and SOVRA_APP_DB_PASSWORD.
Run as CI does: uv run --no-sync python3 tests/integration/test_ftf_0713_p2_run.py --object-store seaweedfs
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import math
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))
sys.path.insert(0, str(ROOT / "tests" / "integration"))

# The production modules this proof exercises (job selection runs it when one of them changes).
EXERCISES = (
    "workers.training.__main__",
    "workers.training.training_job",
    "workers.training.training_job_prepare",
    "workers.training.adapters.axolotl_adapter.checkpoint_manifest",
    "workers.training.adapters.axolotl_adapter.supervisor",
    "workers.training.heartbeat_binding",
    "workers.training.worker_heartbeat",
)


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p5b = _load("ftf_r003_p5b_live", "tests/integration/test_ftf_r003_p5b_prepare_run.py")
real = _load("ftf_r003_p3_real", "tests/integration/test_ftf_r003_p3_real_run.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training.adapters.axolotl_adapter import checkpoint_manifest as cm  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

CID = "FTF-0713-P2"
FAILURES: list[str] = []
CHECKS = [0]
RESUME_STEP = 4
INTERVAL = 4
HEARTBEATS = "compute_lease_heartbeats"
TRAINERS = "compute_lease_trainers"


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def finish() -> None:
    FAILURES.extend(p5b.FAILURES)
    FAILURES.extend(p5b.p5a.FAILURES)
    FAILURES.extend(real.FAILURES)
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} of {CHECKS[0]} {CID} check(s) failed")
        sys.exit(1)
    print(
        f"{CID} the checkpoint hash manifest through training-job run: all {CHECKS[0]} checks passed"
    )
    sys.exit(0)


# ---- the job directory -------------------------------------------------------------------------
def publication(job: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads((job / "publication.json").read_text("ascii"))
    return document


def write_publication(job: Path, document: dict[str, Any]) -> None:
    (job / "publication.json").write_text(json.dumps(document), encoding="ascii")


def tree(job: Path) -> dict[str, str]:
    """Every file under the job directory and its sha256: what "untouched" is judged on."""
    return {
        str(p.relative_to(job)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(job.rglob("*"))
        if p.is_file()
    }


def checkpoint_steps(output: Path) -> list[int]:
    return sorted(
        int(p.name.removeprefix("checkpoint-"))
        for p in output.iterdir()
        if p.is_dir() and p.name.startswith("checkpoint-")
    )


def restore_killed(job: Path, snapshot: Path) -> None:
    """The job directory as the complete run left it, then what a kill right after the complete
    checkpoint 4 leaves: every later checkpoint and every top-level output file deleted."""
    shutil.rmtree(job)
    shutil.copytree(snapshot, job, symlinks=True)
    output = job / "output"
    for step in checkpoint_steps(output):
        if step > RESUME_STEP:
            shutil.rmtree(output / f"checkpoint-{step}")
    for path in output.iterdir():
        if path.is_file():
            path.unlink()


def rerecord(job: Path, step: int, *, eligible_claim: bool = False) -> None:
    """Re-records checkpoint `step` as published now -- its files' names, sizes and sha256 in the
    publication, and its manifest entry exactly as `build_manifest` judges those files -- then
    re-hashes the manifest, so the publication is consistent and only eligibility can refuse.
    `eligible_claim`: the entry is then edited to say full-resume eligible with no reason (and
    the manifest re-hashed again), a hand-made claim the files do not support."""
    document = publication(job)
    again = sv._publish(job / "output" / f"checkpoint-{step}", step)
    for entry in document["checkpoints"]:
        if entry["step"] == step:
            entry["files"] = [list(f) for f in again.files]
            entry["manifest_sha256"] = again.manifest_sha256
    manifest = document["manifest"]
    for index, listed in enumerate(manifest["checkpoints"]):
        if listed["step"] == step:
            rebuilt = cm._checkpoint_entry(step, again.files, listed["dataloader_position"])
            if eligible_claim:
                rebuilt["full_resume_eligible"] = True
                rebuilt["not_eligible_reasons"] = []
            manifest["checkpoints"][index] = rebuilt
    manifest["manifest_sha256"] = cm.manifest_sha256(manifest)
    write_publication(job, document)


def compiled_train_rows(manifest: dict[str, Any]) -> object:
    """The compiled train split's row count as the publication manifest's data section records it
    (`checkpoint_manifest`, from the compile's own file entry), or None when it names no train file."""
    rows = [d.get("rows") for d in manifest.get("data", []) if d.get("role") == "train"]
    return rows[0] if len(rows) == 1 else None


def trainer_train_rows(job: Path) -> int | None:
    """How many rows the trainer's own train dataset held: the `train_rows` the preflight child
    reported (the last JSON line of the kept `run/preflight.log`; the child builds the trainer
    exactly as `axolotl.cli.train` does), or None when there is no such report."""
    try:
        lines = (job / "run" / "preflight.log").read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.startswith("{"):
            try:
                report = json.loads(line)
            except ValueError:
                return None
            rows = report.get("train_rows") if type(report) is dict else None
            return len(rows) if type(rows) is list else None
    return None


def trainer_state(checkpoint: Path) -> dict[str, Any]:
    """The trainer's own `trainer_state.json` in a checkpoint ({} when unreadable)."""
    try:
        state = json.loads((checkpoint / "trainer_state.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return state if type(state) is dict else {}


def skipped(section: str) -> None:
    """A section that cannot run because L1 left no state for it: an explicit failure naming it,
    never a silent skip (a red L1 must not hide how many checks did not run)."""
    check(f"{section} NOT RUN because L1 failed (no completed first run to start from)", False)


# ---- the database ----------------------------------------------------------------------------
def trainers(live: Any, lease_id: str) -> int:
    return int(
        live.env.scalar(
            f"SELECT count(*) FROM {TRAINERS} WHERE lease_id = CAST(:l AS uuid)", l=lease_id
        )
        or 0
    )


class StateWatch:
    """Polls the lease's heartbeat row while a command runs and records each (state, seq) it sees
    change: the order of the states the run beat."""

    def __init__(self, live: Any, lease_id: str) -> None:
        self.live, self.lease_id = live, lease_id
        self.seen: list[tuple[str, int]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)

    def _row(self) -> tuple[str, int] | None:
        rows = self.live.env.rows(
            f"SELECT last_state, seq FROM {HEARTBEATS} WHERE lease_id = CAST(:l AS uuid)",
            l=self.lease_id,
        )
        return (rows[0][0], int(rows[0][1])) if rows else None

    def _poll(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(Exception):
                row = self._row()
                if row is not None and (not self.seen or self.seen[-1] != row):
                    self.seen.append(row)
            self._stop.wait(0.2)

    def __enter__(self) -> StateWatch:
        self._thread.start()
        return self

    def __exit__(self, *_a: object) -> None:
        self._stop.set()
        self._thread.join(5)
        row = self._row()
        if row is not None and (not self.seen or self.seen[-1] != row):
            self.seen.append(row)

    def states(self) -> list[str]:
        ordered: list[str] = []
        for state, _seq in self.seen:
            if not ordered or ordered[-1] != state:
                ordered.append(state)
        return ordered


# ---- sections --------------------------------------------------------------------------------
class Job:
    def __init__(self, live: Any) -> None:
        self.live = live
        self.id = str(uuid.uuid4())
        lease, holder = live.lease()
        code, prepared = live.prepare(lease, holder, self.id)
        check(
            f"L1 prepare on the real stores: PREPARED ({code} {prepared})",
            code == cli.EXIT_SUPPORTED and prepared.get("status") == "PREPARED",
        )
        self.directory = Path(prepared["job_directory"])
        self.digest = prepared["inputs_sha256"]
        self.lease, self.holder = lease, holder
        self.snapshot = live.work.parent / f"{live.work.name}-p2-snapshot"

    def run(self, lease: Any, holder: str) -> tuple[int, dict[str, Any]]:
        code: int
        result: dict[str, Any]
        code, result = self.live.run(lease, holder, self.id, str(self.directory), self.digest)
        return code, result


def section_first_run(job: Job) -> dict[int, float] | None:
    """L1. Returns the uninterrupted run's losses, or None when the run left no completed state
    (a published checkpoint 4) for L2/L3 to start from."""
    live = job.live
    started = time.monotonic()
    code, result = job.run(job.lease, job.holder)
    receipt = result.get("receipt", {})
    completed = code == cli.EXIT_SUPPORTED and result.get("status") == "COMPLETED"
    check(
        f"L1 run: COMPLETED on cpu by the real pinned Axolotl, generation 1, not a resume "
        f"({code} {result}, {time.monotonic() - started:.0f} s)",
        completed
        and receipt.get("publication_generation") == 1
        and receipt.get("resumed_from_step") is None,
    )
    if not (job.directory / "publication.json").is_file():
        check("L1 the run published publication.json", False)
        return None
    document = publication(job.directory)
    manifest = document.get("manifest", {})
    output = job.directory / "output"
    # FTF-0713-P2 A4: the rows the trainer trained on are the compiled dataset's rows, counted
    # from the publication manifest (the compile's record), never a literal.
    compiled = compiled_train_rows(manifest)
    trained = trainer_train_rows(job.directory)
    check(
        f"L1 the compiled train row count the manifest records is the split's served count "
        f"({compiled} vs {live.proof.role_count.get('train')})",
        type(compiled) is int and compiled > 0 and compiled == live.proof.role_count.get("train"),
    )
    check(
        f"L1 the trainer's own train dataset held exactly the compiled rows (preflight "
        f"train_rows {trained} vs manifest {compiled})",
        type(compiled) is int and trained == compiled,
    )
    final = max(checkpoint_steps(output), default=None) if output.is_dir() else None
    state = trainer_state(output / f"checkpoint-{final}") if final is not None else {}
    # The batch, accumulation and epochs of the compiled config the trainer was given; the
    # trainer's own state must report that batch (one CPU device).
    config = cc.load_compiled_inputs(job.directory, job.digest).inputs.config
    micro, accumulate, epochs = (
        config.get("micro_batch_size"),
        config.get("gradient_accumulation_steps"),
        config.get("num_epochs"),
    )
    # The compiled values are the code under test: they must be the experiment's own choice (its
    # stored config, an independent source), or a compile that maps them wrong would pass here.
    chosen = (getattr(live.experiment, "config_json", None) or {}).get("hyperparameters", {})
    check(
        f"L1 the compiled micro batch, accumulation and epochs are the experiment's "
        f"({micro}, {accumulate}, {epochs} vs {chosen.get('micro_batch_size')}, "
        f"{chosen.get('gradient_accumulation_steps')}, {chosen.get('epochs')})",
        micro is not None
        and (micro, accumulate, epochs)
        == (
            chosen.get("micro_batch_size"),
            chosen.get("gradient_accumulation_steps"),
            chosen.get("epochs"),
        ),
    )
    # Axolotl's own step count (`axolotl.utils.trainer.calculate_total_num_steps`, no sample
    # packing, one device): ceil(rows x epochs / (micro batch x accumulation)), set as max_steps.
    expected: int | None = None
    if (
        type(compiled) is int
        and type(micro) is int
        and type(accumulate) is int
        and type(epochs) is int
        and min(compiled, micro, accumulate, epochs) > 0
    ):
        expected = math.ceil(compiled * epochs / (micro * accumulate))
    check(
        f"L1 the trainer stepped through exactly the compiled rows: global_step "
        f"{receipt.get('global_step')} (trainer_state {state.get('global_step')}, max_steps "
        f"{state.get('max_steps')}, batch {state.get('train_batch_size')}) == "
        f"ceil({compiled} rows x {epochs} epoch(s) / (micro batch {micro} x accumulation "
        f"{accumulate})) = {expected}",
        expected is not None
        and state.get("train_batch_size") == micro
        and receipt.get("global_step") == expected
        and state.get("global_step") == expected
        and state.get("max_steps") == expected,
    )
    check(
        f"L1 the receipt's manifest_sha256 is the publication manifest's own sha256 and the one "
        f"its content hashes to ({receipt.get('manifest_sha256')} vs "
        f"{manifest.get('manifest_sha256')})",
        isinstance(manifest.get("manifest_sha256"), str)
        and receipt.get("manifest_sha256") == manifest.get("manifest_sha256")
        and receipt.get("manifest_sha256") == cm.manifest_sha256(manifest),
    )
    base = cc.load_compiled_inputs(job.directory, job.digest).base_manifest_sha256
    check(
        f"L1 the receipt's base_manifest_sha256 is the base manifest the compile recorded and the "
        f"manifest's model section names ({receipt.get('base_manifest_sha256')} vs {base})",
        isinstance(base, str)
        and receipt.get("base_manifest_sha256") == base
        and manifest.get("model", {}).get("base_manifest_sha256") == base,
    )
    published = [c["step"] for c in document.get("checkpoints", [])]
    entries = manifest.get("checkpoints", [])
    check(
        f"L1 the manifest lists every published checkpoint ({published}), each full-resume "
        f"eligible with no reason, checkpoint {RESUME_STEP} among them",
        RESUME_STEP in published
        and [e.get("step") for e in entries] == published
        and all(
            e.get("full_resume_eligible") is True and e.get("not_eligible_reasons") == []
            for e in entries
        ),
    )
    check(
        f"L1 the final artifact is adapter-only and never eligible ({manifest.get('artifact', {}).get('not_eligible_reasons')})",
        manifest.get("artifact", {}).get("full_resume_eligible") is False
        and manifest.get("artifact", {}).get("not_eligible_reasons") == ["adapter_only"],
    )
    check(
        f"L1 the manifest's data section lists the train and validation files only "
        f"({[d.get('role') for d in manifest.get('data', [])]})",
        [d.get("role") for d in manifest.get("data", [])] == ["train", "validation"],
    )
    for step in published:
        eligible, reasons = cm.resume_eligibility(document, step)
        check(
            f"L1 resume_eligibility on the real publication: checkpoint {step} eligible ({reasons})",
            eligible,
        )
    if not (completed and final is not None and RESUME_STEP in checkpoint_steps(output)):
        return None
    uninterrupted = real.losses(output / f"checkpoint-{final}")
    shutil.copytree(job.directory, job.snapshot, symlinks=True)
    return uninterrupted


def refusal(job: Job, label: str, reason: str, damage: Any) -> None:
    live = job.live
    restore_killed(job.directory, job.snapshot)
    damage(job.directory)
    lease, holder = live.lease()
    before = tree(job.directory)
    code, result = job.run(lease, holder)
    check(
        f"L3 {label}: resume_incompatible, {reason} ({code} {result})",
        code != cli.EXIT_SUPPORTED
        and result.get("status") in ("FAILED", "BLOCKED")
        and result.get("code") == "resume_incompatible"
        and result.get("reason") == f"not_full_resume_eligible_{reason}",
    )
    check(
        f"L3 {label}: nothing launched, no trainer recorded for the lease",
        trainers(live, lease.lease_id) == 0,
    )
    check(f"L3 {label}: the job's files exactly as they were", tree(job.directory) == before)


def section_refusals(job: Job) -> None:
    def without(name: str) -> Any:
        def damage(directory: Path) -> None:
            (directory / "output" / f"checkpoint-{RESUME_STEP}" / name).unlink()
            rerecord(directory, RESUME_STEP)

        return damage

    def no_manifest(directory: Path) -> None:
        document = publication(directory)
        del document["manifest"]
        write_publication(directory, document)

    def claimed(directory: Path) -> None:
        (directory / "output" / f"checkpoint-{RESUME_STEP}" / "optimizer.pt").unlink()
        rerecord(directory, RESUME_STEP, eligible_claim=True)

    refusal(
        job,
        "checkpoint 4 without its optimizer state",
        "optimizer_state_missing",
        without("optimizer.pt"),
    )
    refusal(
        job, "checkpoint 4 without its RNG state", "rng_state_missing", without("rng_state.pth")
    )
    refusal(job, "a publication with no manifest", "manifest_absent", no_manifest)
    refusal(
        job,
        "checkpoint 4 without optimizer.pt whose manifest entry was edited to say eligible",
        "manifest_inconsistent",
        claimed,
    )


def section_resume(job: Job, uninterrupted: dict[int, float]) -> None:
    live = job.live
    restore_killed(job.directory, job.snapshot)
    first = publication(job.directory)["manifest"]["manifest_sha256"]
    lease, holder = live.lease()
    with StateWatch(live, lease.lease_id) as watch:
        code, result = job.run(lease, holder)
    receipt = result.get("receipt", {})
    check(
        f"L2 after a kill right after checkpoint 4: COMPLETED, resumed from step 4, generation 2 "
        f"({code} {result})",
        code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and receipt.get("resumed_from_step") == RESUME_STEP
        and receipt.get("publication_generation") == 2,
    )
    output = job.directory / "output"
    resumed = real.losses(output / f"checkpoint-{max(checkpoint_steps(output))}")
    later = sorted(step for step in uninterrupted if step > RESUME_STEP)
    worst = max(
        (abs(resumed.get(s, float("inf")) - uninterrupted[s]) for s in later), default=float("inf")
    )
    check(
        f"L2 the resumed run reproduces the uninterrupted steps {later[:1]}..{later[-1:]} within "
        f"{real.RESUME_LOSS_TOLERANCE} (worst {worst})",
        bool(later) and worst <= real.RESUME_LOSS_TOLERANCE,
    )
    document = publication(job.directory)
    manifest = document.get("manifest", {})
    check(
        f"L2 the resume's receipt carries the new publication's manifest hash "
        f"({receipt.get('manifest_sha256')}; the killed state's was {first})",
        receipt.get("manifest_sha256") == manifest.get("manifest_sha256")
        and receipt.get("manifest_sha256") == cm.manifest_sha256(manifest)
        and document.get("generation") == 2,
    )
    # FTF-0713-F1: the resume ran on the compiled base, and its publication names that base.
    base = cc.load_compiled_inputs(job.directory, job.digest).base_manifest_sha256
    check(
        f"L2 the resume's receipt and its manifest name the base the compile recorded "
        f"({receipt.get('base_manifest_sha256')} vs {base})",
        isinstance(base, str)
        and receipt.get("base_manifest_sha256") == base
        and manifest.get("model", {}).get("base_manifest_sha256") == base
        and document.get("base_manifest_sha256") == base,
    )
    check(
        f"L2 every checkpoint of the new publication is full-resume eligible "
        f"({[(e.get('step'), e.get('not_eligible_reasons')) for e in manifest.get('checkpoints', [])]})",
        manifest.get("checkpoints")
        and all(e.get("full_resume_eligible") is True for e in manifest["checkpoints"]),
    )
    recorded = [
        tuple(r)
        for r in live.env.rows(
            f"SELECT organization_id::text, holder_ref, fencing_epoch, pgid, leader_pid, "
            f"leader_start_ticks FROM {TRAINERS} WHERE lease_id = CAST(:l AS uuid)",
            l=lease.lease_id,
        )
    ]
    # One row per supervised child process group (FTF-0802-F1), not one per run: the resume's
    # children are each recorded for this lease before they may start.
    check(
        f"L2 the resumed run recorded its supervised children for its own lease: this "
        f"organization, holder and fencing epoch, each a distinct real process group ({recorded})",
        len(recorded) >= 1
        and all(r[:3] == (str(live.org), holder, lease.fencing_epoch) for r in recorded)
        and all(r[3] > 1 and r[3] == r[4] and r[5] > 0 for r in recorded)
        and len({r[3:] for r in recorded}) == len(recorded),
    )
    check(
        f"L2 the lease's heartbeat states, in order: starting, running, then one finishing "
        f"before the adapter package (FTF-0715-P3) ({watch.seen})",
        watch.states() == ["starting", "running", "finishing"],
    )
    last = watch.seen[-1] if watch.seen else None
    time.sleep(6)  # one more heartbeat interval (5 s, the store's minimum) and a margin
    rows = live.env.rows(
        f"SELECT last_state, seq FROM {HEARTBEATS} WHERE lease_id = CAST(:l AS uuid)",
        l=lease.lease_id,
    )
    check(
        f"L2 no beat after the command returned ({last} then {[tuple(r) for r in rows]})",
        last is not None and len(rows) == 1 and (rows[0][0], int(rows[0][1])) == last,
    )
    code, again = job.run(lease, holder)
    check(
        f"L2 then the publication is complete again: ALREADY_PUBLISHED, generation 2 ({again})",
        code == cli.EXIT_SUPPORTED
        and again.get("status") == "ALREADY_PUBLISHED"
        and again.get("receipt") == {"publication_generation": 2},
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--object-store", choices=("standin", "seaweedfs"), default="standin")
    options = parser.parse_args()
    split_proof = p5b.split_proof
    migration_url = split_proof._required_env("SOVRA_DATABASE_URL")
    app_password = split_proof._required_env("SOVRA_APP_DB_PASSWORD")
    done = split_proof._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    if FAILURES:
        finish()
    env = split_proof.Env()
    env.owner = create_engine(migration_url)
    app_url = split_proof._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    env.factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    split_proof.seed(env)
    live = p5b.Live(env, app_url, options.object_store)
    live.experiment = live.create_experiment(
        "p2-experiment", hyperparameters__checkpoint_interval_steps=INTERVAL
    )
    job = Job(live)
    try:
        uninterrupted = section_first_run(job)
        # FTF-0713-P2 A5: an L1 failure never silently skips L2/L3. Both run whenever the first
        # run left a completed state to start from, whatever else L1 judged; when it left none,
        # each section that could not run is an explicit failure naming it.
        if uninterrupted is None:
            skipped(
                "L3 refusals (optimizer_state_missing, rng_state_missing, manifest_absent, manifest_inconsistent)"
            )
            skipped("L2 resume after a kill right after checkpoint 4")
        else:
            section_refusals(job)
            section_resume(job, uninterrupted)
    finally:
        shutil.rmtree(job.snapshot, ignore_errors=True)
        shutil.rmtree(live.work, ignore_errors=True)
    finish()


if __name__ == "__main__":
    main()
