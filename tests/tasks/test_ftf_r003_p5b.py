#!/usr/bin/env python3
# ci-extra: axolotl
# ruff: noqa: E501
# mypy: disable-error-code="misc,arg-type,index,assignment,method-assign,unused-ignore,attr-defined"
"""FTF-R003-P5b: `training-job prepare` (fast task test, no database, no trainer).

Every check drives the worker's own entry point (`workers.training.__main__.main`,
`training-job prepare`) through tests/tasks/ftf_r003_live.py; the stored job, the heartbeat store,
the lease row, the stored hardware profile and the object store behind the base-artifact fetch
stand in at the entry point's own seams, nothing inside `prepare_job` does.

  - A (happy path, order): PREPARED with the job directory and the inputs digest `run` takes; the
    base artifact is verified before the first beat, the first beat (`starting`, binding the lease
    to this project, job and worker) is sent before the mount is called, the compile records the
    organization and project; no marker is left; `training-job run` accepts the directory;
  - B (refusals before any work): usage errors exit 2; a missing key or store, every lease
    refusal `run` makes, a job store that is not configured, every refusal of the stored job
    (experiment, artifact, dataset version, Law 12), the device rule -- each BLOCKED, exit 3, with
    no beat, no directory, no marker and the mount never called;
  - C (`SqlJobSource` over recording doubles of the store calls): which stored refusal becomes
    which code, the frozen-hash equality, Law 12 judged before any work, and the wiring proof:
    `training-job prepare` reaches the REAL `TrainingDataMount.mount` (observed, not replaced),
    whose files the compile then reads;
  - D (the job directory): ALREADY_PREPARED for a complete directory (same digest, nothing
    mounted or beaten again); this lease's own marker with an unfinished directory is redone;
    another lease's, organization's or project's marker, a directory with no marker, a complete
    directory of another project and a symlinked marker are `job_directory_exists` with nothing
    touched; a locked marker is `prepare_in_progress`;
  - E (failures after the first beat): a refused first beat, a mount refusal, a refused
    conversation, the CPU parameter cap, the QLoRA gate on the leased (SIMULATED) profile and a
    compile refusal each end typed with the directory and marker removed;
  - F (beats): a long mount is beaten on the interval; a lease lost during the mount ends
    FAILED `lease_lost` with nothing left and the compile never reached; work that does not stop
    in time leaves its marker; `run` proceeds on the lease `prepare` bound and refuses another
    job's;
  - G (the mount, P5a advisory F1): a `data/` that appears after the mount's first check, empty
    or not, is `mount_directory_exists` and is left exactly as it was; `check_sources` reads and
    writes nothing.

The live half (PostgreSQL 16 as `sovra_app`, the real pinned Axolotl on CPU) is
tests/integration/test_ftf_r003_p5b_prepare_run.py.
Run: uv run --no-sync python3 tests/tasks/test_ftf_r003_p5b.py
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
import time
import unittest.mock
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import ftf_r003_fixture as fix  # noqa: E402
import ftf_r003_live as live  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import base_artifact_loading as bal  # noqa: E402
from workers.training import training_data_mount as tdm  # noqa: E402
from workers.training import training_job as tj  # noqa: E402
from workers.training import training_job_prepare as tp  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

import app.artifacts.artifact_crud as artifact_module  # noqa: E402
import app.datasets.dataset_mapping_store as mapping_module  # noqa: E402
import app.datasets.dataset_record_reader as reader_module  # noqa: E402
import app.datasets.dataset_split_manifest_store as split_module  # noqa: E402
import app.datasets.dataset_upload_store as upload_module  # noqa: E402
import app.db.tenant_context as tenant_module  # noqa: E402
import app.training.training_experiment_store as experiment_module  # noqa: E402

CID = "FTF-R003-P5b"
FAILURES: list[str] = []
ORG, PROJECT = uuid.UUID(live.ORG), uuid.UUID(live.PROJECT)
EXPERIMENT = uuid.UUID(live.EXPERIMENT)
OTHER = "55555555-5555-4555-8555-555555555555"


def check(description: str, condition: object) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            # scripts/mutation_gate.py sets this only for a run against a mutant: the first
            # failed check already kills it.
            print(FAILURES[-1])
            sys.exit(1)


def listing(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() and not p.is_symlink() else None)
        for p in sorted(root.rglob("*"))
    }


def job_dir(case: fix.Case) -> Path:
    path: Path = case.root / case.config.config_sha256
    return path


def marker_of(case: fix.Case) -> Path:
    path: Path = case.root / (case.config.config_sha256 + tp.MARKER_SUFFIX)
    return path


def owner_text(case: fix.Case, **change: str) -> str:
    owner = {
        "organization_id": live.ORG,
        "project_id": live.PROJECT,
        "lease_id": live.LEASE,
        "config_sha256": case.config.config_sha256,
    }
    owner.update(change)
    return json.dumps(owner, sort_keys=True)


class Mount:
    """The fixture mount, recording when it was called and what was true at that moment."""

    def __init__(self, case: fix.Case, store: Any, *, action: Any = None) -> None:
        self.case, self.store, self.action = case, store, action
        self.calls: list[dict[str, Any]] = []

    def __call__(self, data_dir: Path) -> Any:
        base = data_dir.parent / "base"
        self.calls.append(
            {
                "beats": len(self.store.beats),
                "base_files": sorted(p.name for p in base.iterdir()) if base.is_dir() else None,
                "marker": marker_of(self.case).exists(),
            }
        )
        if self.action is not None:
            self.action(data_dir)
        return fix.mount(data_dir)


def refused_cleanly(
    label: str,
    case: fix.Case,
    outcome: tuple[int, dict[str, Any]],
    code: str,
    *,
    status: str = "BLOCKED",
    store: Any = None,
    beats: int = 0,
    mount: Mount | None = None,
    reason: str | None = None,
) -> None:
    exit_code, result = outcome
    check(
        f"{label}: {status} {code}, exit 3 (got {exit_code} {result})",
        exit_code == cli.EXIT_BLOCKED
        and result.get("status") == status
        and result.get("code") == code
        and "job_directory" not in result
        and "inputs_sha256" not in result,
    )
    if reason is not None:
        check(f"{label}: reason {reason} ({result.get('reason')})", result.get("reason") == reason)
    left = listing(case.root)
    check(f"{label}: nothing is left in the workspace ({left})", left == [])
    if store is not None:
        check(
            f"{label}: {beats} beat(s) sent ({len(store.beats)})",
            len(store.beats) == beats,
        )
    if mount is not None and beats == 0:
        check(f"{label}: the mount was never called", mount.calls == [])


# -- A: the happy path and its order ------------------------------------------------------------


def _options(*path: str) -> set[str]:
    parser = cli._parser()
    for name in path:
        parser = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        ).choices[name]
    return {flag for action in parser._actions for flag in action.option_strings}


def exact_suite() -> None:
    """What `prepare` shares with the commands beside it, each matched exactly and in seconds:
    the lease and first-beat codes are passed on as given, a lease already past its deadline is
    lost before the wait, and the parser gives each command only its own flags."""
    case = fix.build()
    store = live.Store(facts=wh.HeartbeatRefused(" Lease_Not_Found"))
    _, result = live.prepare_command(case, store=store, source=live.Source(case))
    check(
        f"X1 a lease refusal code is matched exactly, never folded ({result})",
        result.get("code") == " Lease_Not_Found" and store.beats == [],
    )
    case = fix.build()
    with unittest.mock.patch.object(
        wh.Heartbeater, "beat", side_effect=wh.LeaseLost(" Worker_Mismatch")
    ):
        _, result = live.prepare_command(case, store=live.Store(), source=live.Source(case))
    check(
        f"X2 a lost-lease code on the first beat is matched exactly, never folded ({result})",
        result.get("code") == " Worker_Mismatch",
    )

    case = fix.build()
    shouting = SimpleNamespace(
        provider="local_nvidia", resource_id=None, holder_ref=live.HOLDER, fencing_epoch=7,
        state="ACTIVE",
    )  # fmt: skip
    store = live.Store(facts=shouting)
    _, result = live.prepare_command(case, store=store, source=live.Source(case))
    check(
        f"X6 a lease state is matched exactly: ACTIVE is not active ({result})",
        result.get("code") == "lease_not_active" and store.beats == [],
    )
    case = fix.build()
    source = live.Source(case)
    with unittest.mock.patch.object(
        wh.Heartbeater, "beat", return_value=SimpleNamespace(status="MISSED", code="store_slow")
    ):
        _, result = live.prepare_command(case, store=live.Store(), source=source)
    check(
        f"X7 a first beat that is not ACCEPTED blocks prepare as heartbeat_unconfirmed ({result})",
        result.get("code") == "heartbeat_unconfirmed"
        and result.get("status") == "BLOCKED"
        and listing(case.root) == [],
    )

    waits: list[float | None] = []
    beats: list[int] = []

    class Process:
        def wait(self, timeout: float | None = None) -> int:
            waits.append(timeout)
            return 0

    def beat() -> bool:
        beats.append(1)
        return True

    now = time.monotonic()
    token = wh.RUN_HEARTBEAT.set((beat, 10.0, lambda: now - 1.0))
    answered: object
    try:
        answered = sv.wait_beating(Process(), 1000.0, now)
    except sv.AxolotlRunError as lost:
        answered = lost.code
    finally:
        wh.RUN_HEARTBEAT.reset(token)
    check(
        "X3 a lease deadline already passed is lease_lost before any wait or beat "
        f"({answered!r}, waits {waits}, beats {beats})",
        answered == "lease_lost" and waits == [] and beats == [],
    )

    waits.clear()
    with unittest.mock.patch.object(sv.time, "monotonic", return_value=100.0):
        token = wh.RUN_HEARTBEAT.set((beat, 10.0, lambda: 100.0))
        try:
            answered = sv.wait_beating(Process(), 1000.0, 100.0)
        except sv.AxolotlRunError as lost:
            answered = lost.code
        finally:
            wh.RUN_HEARTBEAT.reset(token)
    check(
        "X8 a lease deadline reached exactly now is lease_lost before any wait or beat "
        f"({answered!r}, waits {waits}, beats {beats})",
        answered == "lease_lost" and waits == [] and beats == [],
    )

    spent: list[float | None] = []

    class Slow:
        def wait(self, timeout: float | None = None) -> int:
            spent.append(timeout)
            if len(spent) == 1:
                raise subprocess.TimeoutExpired("trainer", timeout or 0.0)
            return 0

    with unittest.mock.patch.object(sv.time, "monotonic", return_value=100.0):
        token = wh.RUN_HEARTBEAT.set((beat, 10.0, lambda: 1000.0))
        try:
            answered = sv.wait_beating(Slow(), 0.0, 100.0)
        except subprocess.TimeoutExpired:
            answered = "timeout"
        except sv.AxolotlRunError as lost:
            answered = lost.code
        finally:
            wh.RUN_HEARTBEAT.reset(token)
    check(
        "X9 a wait that ends exactly at the wall-clock budget is the budget's timeout, with no "
        f"beat and no second wait ({answered!r}, waits {spent}, beats {beats})",
        answered == "timeout" and spent == [0.0] and beats == [],
    )

    check(
        "X4 `device-lease terminate` takes --holder-ref and `device-lease status` does not",
        "--holder-ref" in _options("device-lease", "terminate")
        and "--holder-ref" not in _options("device-lease", "status")
        and "--lease-id" in _options("device-lease", "status"),
    )
    check(
        "X5 `byoc-kubernetes logs` takes --limit-bytes; `status` and `cancel` do not",
        "--limit-bytes" in _options("byoc-kubernetes", "logs")
        and "--limit-bytes" not in _options("byoc-kubernetes", "status")
        and "--limit-bytes" not in _options("byoc-kubernetes", "cancel"),
    )


def happy_suite() -> None:
    case = fix.build()
    store = live.Store()
    mount = Mount(case, store)
    source = live.Source(case, mount=mount)
    code, result = live.prepare_command(case, store=store, source=source)
    job = job_dir(case)
    check(
        f"A1 prepare: PREPARED, exit 0, the job directory and the inputs digest ({code} {result})",
        code == cli.EXIT_SUPPORTED
        and result
        == {
            "status": "PREPARED",
            "job_directory": str(job),
            "inputs_sha256": hashlib.sha256(
                (job / "axolotl" / "compiled.json").read_bytes()
            ).hexdigest(),
        },
    )
    check(
        f"A2 the stored job was asked for this project and experiment once ({source.asked})",
        source.asked == [(PROJECT, EXPERIMENT)],
    )
    check(
        f"A3 the mount was called once, after the base artifact was verified into base/ "
        f"({mount.calls})",
        len(mount.calls) == 1
        and mount.calls[0]["base_files"] is not None
        and "tokenizer.json" in mount.calls[0]["base_files"],
    )
    check(
        f"A4 the first beat was accepted BEFORE the mount was called ({mount.calls})",
        len(mount.calls) == 1 and mount.calls[0]["beats"] == 1,
    )
    first = store.beats[0]
    check(
        "A5 the first beat is `starting`, for this lease, holder, epoch, project, job and worker",
        (
            first.last_state,
            str(first.lease_id),
            first.holder_ref,
            first.fencing_epoch,
            str(first.organization_id),
            str(first.project_id),
            str(first.job_id),
            first.worker_id,
        )
        == (
            "starting",
            live.LEASE,
            live.HOLDER,
            7,
            live.ORG,
            live.PROJECT,
            live.JOB,
            live.WORKER,
        ),
    )
    check(
        "A6 every prepare beat is `starting`", all(b.last_state == "starting" for b in store.beats)
    )
    check("A7 the marker was held while the mount ran", mount.calls[0]["marker"] is True)
    check(
        f"A8 no marker is left: the workspace holds the job directory only "
        f"({sorted(p.name for p in case.root.iterdir())})",
        sorted(p.name for p in case.root.iterdir()) == [case.config.config_sha256],
    )
    loaded = cc.load_compiled_inputs(job, result["inputs_sha256"])
    check(
        f"A9 the compile recorded the organization and project ({loaded.organization_id} "
        f"{loaded.project_id})",
        (loaded.organization_id, loaded.project_id) == (live.ORG, live.PROJECT),
    )
    check(
        "A10 the compile recorded the base manifest `run` requires",
        loaded.base_manifest_sha256 == sv.base_manifest_sha256(job / "base"),
    )
    check(
        "A11 the compiled train file holds one tokenized row per served train row",
        len((job / "axolotl" / "train.jsonl").read_text().splitlines()) == len(case.train_rows),
    )
    # `training-job run` takes exactly what prepare printed: with a trainer that cannot start, it
    # gets as far as launching (FAILED), never an inputs, owner, base or lease refusal.
    before = len(store.beats)
    run_code, run_result = live.run_command(
        job, result["inputs_sha256"], store=store, interpreter="/nonexistent/python"
    )
    check(
        f"A12 `training-job run` accepts the prepared directory and digest and reaches the launch "
        f"({run_code} {run_result})",
        run_result.get("status") == "FAILED" and len(store.beats) > before,
    )


# -- B: refusals before any work ----------------------------------------------------------------


def before_work_suite() -> None:
    def attempt(label: str, code: str, reason: str | None = None, **kwargs: Any) -> None:
        case = kwargs.pop("case", None) or fix.build()
        store = kwargs.pop("store", None) or live.Store()
        mount = Mount(case, store)
        source = kwargs.pop("source", None) or live.Source(case, mount=mount)
        if isinstance(source, live.Source):
            source.mount = mount
        outcome = live.prepare_command(case, store=store, source=source, **kwargs)
        refused_cleanly(label, case, outcome, code, store=store, mount=mount, reason=reason)
        if code in LEASE_CODES:
            check(
                f"{label}: refused before the stored job was read",
                not isinstance(source, live.Source) or source.asked == [],
            )

    # usage (exit 2): nothing is read at all
    for label, over in (
        ("B1 an organization id that is not canonical", {"organization_id": live.ORG.upper()}),
        ("B2 an experiment id that is not a UUID", {"experiment_id": "experiment-1"}),
        ("B3 a job id that is not canonical", {"job_id": "{" + live.JOB + "}"}),
        ("B4 a lease id that is not a UUID", {"lease_id": "lease"}),
        ("B5 a project id that is not a UUID", {"project_id": "p"}),
        ("B6 a relative work directory", {"work_dir": "relative/dir"}),
        ("B7 a work directory that does not exist", {"work_dir": "/nonexistent/ftf-r003-p5b"}),
        ("B8 a device that is neither cpu nor cuda", {"device": "mps"}),
    ):
        case = fix.build()
        store = live.Store()
        source = live.Source(case)
        code, result = live.prepare_command(case, store=store, source=source, **over)
        check(
            f"{label}: usage error, exit 2, nothing read ({code} {result})",
            code == cli.EXIT_USAGE
            and store.asked == []
            and source.asked == []
            and listing(case.root) == [],
        )
    case = fix.build()
    argv = ["training-job", "prepare"]
    for flag, value in (
        ("--organization-id", live.ORG),
        ("--project-id", live.PROJECT),
        ("--experiment-id", live.EXPERIMENT),
        ("--job-id", live.JOB),
        ("--lease-id", live.LEASE),
        ("--holder-ref", live.HOLDER),
        ("--worker-id", live.WORKER),
        ("--artifact-bucket", fix.fx.CONNECTION.expected_bucket),
        ("--tenant-key-prefix", fix.fx.CONNECTION.tenant_key_prefix),
        ("--device", "cpu"),
        ("--work-dir", str(case.root)),
    ):
        argv += [flag, value]
    with contextlib.redirect_stderr(open(os.devnull, "w")):
        code = cli.main(argv, env={})
    check(
        f"B9 without the SOVRA_STORAGE_S3_* variables: usage error, exit 2 ({code})",
        code == cli.EXIT_USAGE,
    )

    attempt("B10 no job identity key", "key_not_configured", key=None)
    facts = live.Store().facts
    for label, code, store in (
        (
            "B11 a lease held by another holder",
            "lease_not_found",
            live.Store(facts=SimpleNamespace(**{**vars(facts), "holder_ref": "someone-else"})),
        ),
        (
            "B12 a lease of another provider",
            "lease_not_found",
            live.Store(facts=SimpleNamespace(**{**vars(facts), "provider": "byoc_kubernetes"})),
        ),
        (
            "B13 a lease bound to another job",
            "lease_not_found",
            live.Store(bound=(live.PROJECT, OTHER, live.WORKER)),
        ),
        (
            "B14 a lease bound to another project",
            "lease_not_found",
            live.Store(bound=(OTHER, live.JOB, live.WORKER)),
        ),
        (
            "B15 a lease bound to another worker",
            "lease_not_found",
            live.Store(bound=(live.PROJECT, live.JOB, "worker-2")),
        ),
        (
            "B16 a released lease",
            "lease_not_active",
            live.Store(facts=SimpleNamespace(**{**vars(facts), "state": "released"})),
        ),
        (
            "B17 an unknown lease",
            "lease_not_found",
            live.Store(facts=tj.wh.HeartbeatRefused("lease_not_found")),
        ),
    ):
        attempt(label, code, store=store)

    # the heartbeat store not configured: the entry point hands None to prepare_job
    case = fix.build()
    source = live.Source(case)
    outcome = live.prepare_command(case, store=None, source=source)
    refused_cleanly("B18 no heartbeat store", case, outcome, "heartbeat_store_not_configured")
    check("B18 ...and the stored job was not read", source.asked == [])

    case = fix.build()
    store = live.Store()
    outcome = live.prepare_command(case, store=store, source=live.NO_JOB_STORE)
    refused_cleanly("B19 no job store", case, outcome, "job_store_not_configured", store=store)

    for number, code in enumerate(
        (
            "experiment_not_found",
            "config_integrity_failed",
            "artifact_not_found",
            "dataset_version_not_found",
            "dataset_version_not_approved",
            "dataset_version_changed",
            "manifest_tampered",
            "leakage_not_clear",
            "quality_not_clear",
            "quality_report_changed",
            "grant_changed",
            "storage_not_configured",
            "heldout_split_refused",
            "dataset_purpose_refused",
            "dataset_not_found",
            "mapping_purpose_refused",
        ),
        start=20,
    ):
        case = fix.build()
        attempt(
            f"B{number} the stored job refused {code}",
            code,
            case=case,
            source=live.Source(case, refuse=code),
        )

    attempt(
        "B36 --device cpu for a QLoRA job",
        "cpu_proof_not_eligible",
        "cpu_runs_fp32_lora_only",
        case=fix.build(method="qlora", dtype="bf16"),
    )
    attempt(
        "B37 --device cpu for a bf16 LoRA job",
        "cpu_proof_not_eligible",
        "cpu_runs_fp32_lora_only",
        case=fix.build(dtype="bf16"),
    )
    attempt("B38 --device cuda with no stored profile reader", "profile_missing", device="cuda")
    attempt(
        "B39 --device cuda with no profile for the leased device",
        "profile_missing",
        device="cuda",
        profiles=live.Profiles(None),
    )
    profiles = live.Profiles(object())
    attempt(
        "B40 --device cuda with a lease that has no device",
        "profile_missing",
        device="cuda",
        profiles=profiles,
        device_uuid=None,
    )
    check("B40 ...and the profile reader was not asked", profiles.asked == [])
    asked = live.Profiles(None)
    attempt("B41 --device cuda asks for the leased device", "profile_missing", device="cuda", profiles=asked)  # fmt: skip
    check(
        f"B41 ...the stored profile was read for this worker and the leased device ({asked.asked})",
        asked.asked == [(live.WORKER, live.DEVICE_UUID)],
    )

    # a base artifact that is refused: no beat, no mount, nothing left
    case = fix.build()
    store = live.Store()
    mount = Mount(case, store)

    def no_object(url: str, policy: Any, **kwargs: Any) -> Any:
        raise bal.OutboundGuardError("unreachable")

    outcome = live.prepare_command(
        case, store=store, source=live.Source(case, mount=mount), fetch=no_object
    )
    refused_cleanly(
        "B42 an object store that does not answer",
        case,
        outcome,
        "object_store_unavailable",
        store=store,
        mount=mount,
    )


LEASE_CODES = frozenset({"key_not_configured", "lease_not_found", "lease_not_active"})


# -- C: SqlJobSource over recording doubles of the store calls ----------------------------------

FACTORY: Any = object()


class Stores:
    """Recording doubles of the store calls `SqlJobSource` and the mount make (the database,
    never the source or the mount themselves)."""

    def __init__(self, case: fix.Case) -> None:
        self.case = case
        self.calls: list[tuple[Any, ...]] = []
        self.experiment_error: BaseException | None = None
        self.artifact_error: BaseException | None = None
        self.split_error: BaseException | None = None
        self.frozen = "f" * 64
        self.served_frozen = "f" * 64
        self.rows = [*case.train_rows, *case.validation_rows]
        self.purpose = "training"
        self.on_read: Callable[[], None] | None = None
        self.expunged: list[Any] = []
        conversations = [*case.train, *case.validation]
        self.records = [
            reader_module.DatasetRecord(
                record_id=row.record_id,
                batch_position=row.batch_position,
                source_index=row.batch_position,
                group_key=None,
                normalized_sha256=row.normalized_sha256,
                content={"messages": conversation.messages},
                record_sha256=row.record_sha256,
            )
            for row, conversation in zip(self.rows, conversations, strict=True)
        ]
        self.tool_schemas = dict(case.train[0].tool_schemas)

    def experiment(self, session: Any, context: Any, project_id: Any, experiment_id: Any) -> Any:
        self.calls.append(("experiment", context.organization_id, project_id, experiment_id))
        if self.experiment_error is not None:
            raise self.experiment_error
        return SimpleNamespace(
            config_json=self.case.config.doc,
            config_sha256=self.case.config.config_sha256,
            frozen_manifest_sha256=self.frozen,
            trainable_artifact_id="ARTIFACT-ID",
            split_manifest_id="MANIFEST-ID",
        )

    def artifact(self, session: Any, context: Any, artifact_id: Any) -> Any:
        self.calls.append(("artifact", context.organization_id, artifact_id))
        if self.artifact_error is not None:
            raise self.artifact_error
        return self.case.artifact

    def split(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("split", context.organization_id, kw))
        if self.split_error is not None:
            raise self.split_error
        return SimpleNamespace(frozen_manifest_sha256=self.served_frozen, rows=tuple(self.rows))

    def get_dataset(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("get_dataset", context.organization_id, kw))
        return SimpleNamespace(purpose=self.purpose)

    def resolve(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("resolve", context.organization_id, kw))
        return SimpleNamespace(mapping="MAPPING", approved_purpose=kw["purpose"])

    def read(self, session: Any, context: Any, **kw: Any) -> Any:
        self.calls.append(("read", context.organization_id, kw))
        if self.on_read is not None:
            self.on_read()
        return reader_module.DatasetRecords(
            dataset_sha256="s", tool_schemas=self.tool_schemas, records=iter(self.records)
        )

    @contextlib.contextmanager
    def scoped(self, factory: Any, context: Any) -> Iterator[Any]:
        self.calls.append(("session", factory, context.organization_id))
        yield SimpleNamespace(expunge=self.expunged.append)

    def names(self) -> list[str]:
        return [c[0] for c in self.calls if c[0] != "session"]


@contextlib.contextmanager
def patched(stores: Stores) -> Iterator[Stores]:
    targets = (
        (experiment_module, "get_training_experiment", stores.experiment),
        (artifact_module, "get_artifact", stores.artifact),
        (split_module, "load_training_split", stores.split),
        (upload_module, "get_dataset", stores.get_dataset),
        (mapping_module, "resolve_approved_mapping", stores.resolve),
        (reader_module, "read_dataset_records", stores.read),
        (tenant_module, "tenant_scoped_session_for", stores.scoped),
    )
    saved = [(module, name, getattr(module, name)) for module, name, _ in targets]
    for module, name, value in targets:
        setattr(module, name, value)
    try:
        yield stores
    finally:
        for module, name, value in saved:
            setattr(module, name, value)


def sql_source(storage: Any = "STORAGE") -> tp.SqlJobSource:
    return tp.SqlJobSource(FACTORY, ORG, storage=lambda: storage)


def source_code(stores: Stores, **kwargs: Any) -> str | None:
    with patched(stores):
        try:
            sql_source(**kwargs).resolve(PROJECT, EXPERIMENT)
        except tp.PrepareRefused as refused:
            return refused.code
    return None


def source_suite() -> None:
    case = fix.build()

    def refused(label: str, code: str, edit: Callable[[Stores], object], **kwargs: Any) -> Stores:
        stores = Stores(case)
        edit(stores)
        got = source_code(stores, **kwargs)
        check(f"{label}: {code} (got {got})", got == code)
        check(
            f"{label}: no record was read ({stores.names()})",
            "read" not in stores.names(),
        )
        return stores

    def experiment_error(code: str) -> Callable[[Stores], None]:
        def edit(stores: Stores) -> None:
            stores.experiment_error = experiment_module.TrainingExperimentError(code)

        return edit

    def split_error(code: str) -> Callable[[Stores], None]:
        def edit(stores: Stores) -> None:
            stores.split_error = split_module.SplitManifestError(code)

        return edit

    stores = refused("C1 an experiment that is not found", "experiment_not_found", experiment_error("not_found"))  # fmt: skip
    check(
        f"C1 ...nothing after the experiment was read ({stores.names()})",
        stores.names() == ["experiment"],
    )
    refused(
        "C2 an experiment whose document no longer hashes to its digest",
        "config_integrity_failed",
        experiment_error("config_integrity_failed"),
    )
    refused(
        "C3 any other experiment refusal answers as not found",
        "experiment_not_found",
        experiment_error("split_manifest_not_locked"),
    )

    def no_artifact(stores: Stores) -> None:
        stores.artifact_error = artifact_module.ArtifactNotFoundError("gone")

    stores = refused("C4 an artifact that is not found", "artifact_not_found", no_artifact)
    check(f"C4 ...the split was not read ({stores.names()})", "split" not in stores.names())
    for label, stored, code in (
        (
            "C5 a manifest that is missing or another project's or organization's",
            "manifest_not_found",
            "dataset_version_not_found",
        ),  # fmt: skip
        ("C6 a manifest that is not locked", "manifest_not_locked", "dataset_version_not_approved"),
        ("C7 a tampered manifest", "manifest_tampered", "manifest_tampered"),
        ("C8 a leakage report that is not clear", "leakage_not_clear", "leakage_not_clear"),
        ("C9 a quality report that is not clear", "quality_not_clear", "quality_not_clear"),
        ("C10 a changed quality report", "quality_report_changed", "quality_report_changed"),
        ("C11 a changed grant", "grant_changed", "grant_changed"),
    ):
        stores = refused(label, code, split_error(stored))
        check(
            f"{label}: no dataset was read ({stores.names()})",
            "get_dataset" not in stores.names(),
        )

    def other_version(stores: Stores) -> None:
        stores.served_frozen = "e" * 64

    stores = refused(
        "C12 a locked manifest whose frozen hash is not the experiment's",
        "dataset_version_changed",
        other_version,
    )
    check(
        f"C12 ...no dataset was read ({stores.names()})",
        "get_dataset" not in stores.names(),
    )
    for label, served in (
        ("C12b the experiment's hash in another letter case", "F" * 64),
        ("C12c the experiment's hash with a trailing space", "f" * 64 + " "),
    ):

        def variant(stores: Stores, served: str = served) -> None:
            stores.served_frozen = served

        refused(f"{label} is not the experiment's hash", "dataset_version_changed", variant)

    def stored_in_another_case(stores: Stores) -> None:
        stores.frozen = "F" * 64 + " "  # the experiment's own stored value is the odd one

    refused(
        "C12d a served hash that equals the experiment's only after normalising the experiment's",
        "dataset_version_changed",
        stored_in_another_case,
    )
    stores = refused("C13 no dataset storage configured", "storage_not_configured", lambda s: None, storage=None)  # fmt: skip
    check(f"C13 ...no dataset was read ({stores.names()})", "get_dataset" not in stores.names())

    def held_out_row(stores: Stores) -> None:
        stores.rows = [
            *stores.rows,
            fix.assignment_rows("final_qualification", 1)[0],
        ]

    stores = refused("C14 Law 12: a served final-qualification row", "heldout_split_refused", held_out_row)  # fmt: skip
    check(
        f"C14 ...refused before any dataset was read ({stores.names()})",
        "get_dataset" not in stores.names(),
    )

    def held_out_source(stores: Stores) -> None:
        stores.purpose = "held_out_evaluation"

    refused("C15 Law 12: a held-out source dataset", "dataset_purpose_refused", held_out_source)

    def development_source(stores: Stores) -> None:
        stores.purpose = "candidate_development"

    refused("C16 Law 12: a development source dataset", "dataset_purpose_refused", development_source)  # fmt: skip

    stores = Stores(case)
    with patched(stores):
        inputs = sql_source().resolve(PROJECT, EXPERIMENT)
    check(
        "C17 the resolved config is the stored document and digest",
        inputs.config.doc == case.config.doc
        and inputs.config.config_sha256 == case.config.config_sha256,
    )
    check(
        "C18 the artifact row was detached from its session and returned",
        inputs.artifact is case.artifact and stores.expunged == [case.artifact],
    )
    check(
        f"C19 every read was in this organization's session, for this project, experiment, "
        f"artifact and manifest ({stores.calls[:4]})",
        ("experiment", ORG, PROJECT, EXPERIMENT) in stores.calls
        and ("artifact", ORG, "ARTIFACT-ID") in stores.calls
        and ("split", ORG, {"project_id": PROJECT, "manifest_id": "MANIFEST-ID"}) in stores.calls
        and all(c[1:] == (FACTORY, ORG) for c in stores.calls if c[0] == "session"),
    )
    mounted = getattr(inputs.mount, "__self__", None)
    check(
        "C20 the mount is the real TrainingDataMount.mount over the served rows",
        isinstance(mounted, tdm.TrainingDataMount)
        and inputs.mount.__func__ is tdm.TrainingDataMount.mount  # type: ignore[attr-defined]
        and inputs.splits_of.__func__ is tdm.TrainingDataMount.splits_of  # type: ignore[attr-defined]
        and mounted._rows == tuple(stores.rows)
        and (mounted._org, mounted._project, mounted._storage) == (ORG, PROJECT, "STORAGE")
        and mounted._role_sha256
        == {
            "train": case.config.doc["server"]["train_role_sha256"],
            "validation": case.config.doc["server"]["validation_role_sha256"],
        },
    )
    check(
        f"C21 Law 12 was judged at resolve: each source's dataset and mapping, no record read "
        f"({stores.names()})",
        stores.names() == ["experiment", "artifact", "split", "get_dataset", "resolve"],
    )

    # The wiring proof (Law 7): `training-job prepare` -> prepare_job -> prepare_training_job ->
    # the REAL TrainingDataMount.mount (observed, never replaced), whose files the compile reads.
    case = fix.build()
    stores = Stores(case)
    store = live.Store()
    seen: list[Path] = []
    real_mount = tdm.TrainingDataMount.mount

    def observed(self: Any, data_dir: Path) -> Any:
        seen.append(data_dir)
        return real_mount(self, data_dir)

    tdm.TrainingDataMount.mount = observed  # type: ignore[method-assign]
    try:
        with patched(stores):
            code, result = live.prepare_command(case, store=store, source=sql_source())
            again_code, again = live.prepare_command(case, store=store, source=sql_source())
    finally:
        tdm.TrainingDataMount.mount = real_mount  # type: ignore[method-assign]
    job = job_dir(case)
    check(
        f"C22 `training-job prepare` over the stored job: PREPARED ({code} {result})",
        code == cli.EXIT_SUPPORTED and result.get("status") == "PREPARED",
    )
    check(
        f"C23 it reached the real TrainingDataMount.mount once, on <job>/data ({seen})",
        seen == [job / "data"],
    )
    train_lines = (job / "data" / "train.jsonl").read_text("ascii").splitlines()
    check(
        "C24 the mount wrote each role's conversations in the served row order",
        [json.loads(line)["messages"] for line in train_lines]
        == [json.loads(json.dumps(c.messages)) for c in case.train]
        and len((job / "data" / "validation.jsonl").read_text("ascii").splitlines())
        == len(case.validation),
    )
    check(
        "C25 the compile read them: one tokenized row per mounted conversation",
        len((job / "axolotl" / "train.jsonl").read_text().splitlines()) == len(train_lines),
    )
    check(
        f"C26 a second prepare is ALREADY_PREPARED with the same digest and never a second mount "
        f"({again_code} {again} {seen})",
        again_code == cli.EXIT_SUPPORTED
        and again
        == {
            "status": "ALREADY_PREPARED",
            "job_directory": str(job),
            "inputs_sha256": result.get("inputs_sha256"),
        }
        and seen == [job / "data"]
        and stores.names().count("read") == 1,
    )


# -- D: the job directory -----------------------------------------------------------------------


def directory_suite() -> None:
    case = fix.build()
    store = live.Store()
    mount = Mount(case, store)
    source = live.Source(case, mount=mount)
    _, first = live.prepare_command(case, store=store, source=source)
    beats = len(store.beats)
    before = snapshot(case.root)
    code, second = live.prepare_command(case, store=store, source=source)
    check(
        f"D1 a second prepare of a prepared job: ALREADY_PREPARED, the same digest ({second})",
        code == cli.EXIT_SUPPORTED
        and second
        == {
            "status": "ALREADY_PREPARED",
            "job_directory": first["job_directory"],
            "inputs_sha256": first["inputs_sha256"],
        },
    )
    check(
        "D2 ...never a second mount, no beat, nothing changed on disk",
        len(mount.calls) == 1 and len(store.beats) == beats and snapshot(case.root) == before,
    )
    other_lease = str(uuid.uuid4())
    code, third = live.prepare_command(
        case, store=live.Store(), source=source, lease_id=other_lease
    )
    check(
        f"D3 the complete directory under another lease of this project: ALREADY_PREPARED ({third})",
        code == cli.EXIT_SUPPORTED
        and third.get("status") == "ALREADY_PREPARED"
        and len(mount.calls) == 1,
    )

    def refused_untouched(label: str, case: fix.Case, code: str, **kwargs: Any) -> None:
        store = live.Store()
        mount = Mount(case, store)
        before = snapshot(case.root)
        exit_code, result = live.prepare_command(
            case, store=store, source=live.Source(case, mount=mount), **kwargs
        )
        check(
            f"{label}: BLOCKED {code} ({exit_code} {result})",
            exit_code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and result.get("code") == code,
        )
        check(
            f"{label}: nothing touched, nothing mounted, no beat",
            snapshot(case.root) == before and mount.calls == [] and store.beats == [],
        )

    def unfinished(case: fix.Case, marker: str | None) -> None:
        job = job_dir(case)
        (job / "data").mkdir(parents=True)
        (job / "data" / "train.jsonl").write_text("left by a killed prepare\n")
        if marker is not None:
            marker_of(case).write_text(marker)

    # the complete directory of ANOTHER project: not this caller's
    refused_untouched(
        "D4 a complete directory recorded for another project", case, "job_directory_exists",
        project_id=OTHER,
    )  # fmt: skip
    # a complete directory changed afterwards, with no marker: not ours to redo
    (job_dir(case) / "axolotl" / "train.jsonl").write_text("changed\n")
    refused_untouched("D5 a directory that no longer verifies, with no marker", case, "job_directory_exists")  # fmt: skip

    case = fix.build()
    unfinished(case, None)
    refused_untouched("D6 an unfinished directory with no marker", case, "job_directory_exists")
    check(
        "D6 ...and the refused prepare left no marker of its own",
        not marker_of(case).exists(),
    )

    for label, change in (
        ("D7 another lease's marker", {"lease_id": other_lease}),
        ("D8 another organization's marker", {"organization_id": OTHER}),
        ("D9 another project's marker", {"project_id": OTHER}),
        ("D10 a marker for another config", {"config_sha256": "0" * 64}),
    ):
        case = fix.build()
        unfinished(case, owner_text(case, **change))
        refused_untouched(label, case, "job_directory_exists")
    case = fix.build()
    marker_of(case).write_text(owner_text(case, lease_id=other_lease))
    refused_untouched("D11 another lease's marker with no directory yet", case, "job_directory_exists")  # fmt: skip
    case = fix.build()
    marker_of(case).write_text(owner_text(case) + " ")
    refused_untouched("D12 a marker that is not exactly this owner's bytes", case, "job_directory_exists")  # fmt: skip
    case = fix.build()
    elsewhere = case.root / "elsewhere"
    elsewhere.write_text(owner_text(case))
    marker_of(case).symlink_to(elsewhere)
    refused_untouched("D13 a symlinked marker", case, "job_directory_exists")

    # this lease's own marker and an unfinished directory: a killed prepare, redone
    case = fix.build()
    unfinished(case, owner_text(case))
    store = live.Store()
    mount = Mount(case, store)
    code, redone = live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
    check(
        f"D14 this lease's own unfinished directory is removed and the job prepared ({redone})",
        code == cli.EXIT_SUPPORTED
        and redone.get("status") == "PREPARED"
        and len(mount.calls) == 1
        and not (job_dir(case) / "data" / "train.jsonl").exists()
        and not marker_of(case).exists(),
    )
    # this lease's own marker beside a COMPLETE directory: never redone
    marker_of(case).write_text(owner_text(case))
    code, kept = live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
    check(
        f"D15 a complete directory is never redone, own marker or not ({kept})",
        kept.get("status") == "ALREADY_PREPARED"
        and kept.get("inputs_sha256") == redone.get("inputs_sha256")
        and len(mount.calls) == 1,
    )
    # ...but one that no longer verifies, under this lease's own marker, is this lease's to redo
    (job_dir(case) / "axolotl" / "train.jsonl").write_text("changed\n")
    code, again = live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
    check(
        f"D16 a directory that no longer verifies, under this lease's own marker, is redone ({again})",
        again.get("status") == "PREPARED"
        and again.get("inputs_sha256") == redone.get("inputs_sha256")
        and len(mount.calls) == 2,
    )

    # a marker another prepare holds locked
    case = fix.build()
    marker_of(case).write_text(owner_text(case))
    holder = os.open(marker_of(case), os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        refused_untouched("D17 a marker another prepare holds locked", case, "prepare_in_progress")
    finally:
        os.close(holder)

    # the marker is locked for as long as the command works
    case = fix.build()
    store = live.Store()
    probe: list[str] = []

    def locked_now(data_dir: Path) -> None:
        descriptor = os.open(marker_of(case), os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            probe.append("free")
        except OSError:
            probe.append("locked")
        finally:
            os.close(descriptor)
        probe.append(Path(marker_of(case)).read_text())

    live.prepare_command(
        case, store=store, source=live.Source(case, mount=Mount(case, store, action=locked_now))
    )
    check(
        f"D18 while the mount runs the marker is locked and names this owner ({probe})",
        probe == ["locked", owner_text(case)],
    )

    case = fix.build()
    blocker = case.root / "not-a-directory"
    blocker.write_text("x")
    store = live.Store()
    outcome = live.prepare_command(case, store=store, work_dir=str(blocker))
    check(
        f"D19 a work directory that is a file: usage error ({outcome})",
        outcome[0] == cli.EXIT_USAGE and store.beats == [],
    )


# -- E: failures after the first beat -----------------------------------------------------------


def after_beat_suite() -> None:
    for label, store, code in (
        (
            "E1 a first beat refused as not active",
            live.Store(refuse="lease_not_active"),
            "lease_not_active",
        ),  # fmt: skip
        (
            "E2 a first beat refused for another worker",
            live.Store(refuse="worker_mismatch"),
            "lease_not_found",
        ),  # fmt: skip
        (
            "E3 a first beat refused as unknown",
            live.Store(refuse="lease_not_found"),
            "lease_not_found",
        ),  # fmt: skip
    ):
        case = fix.build()
        mount = Mount(case, store)
        entered: list[Path] = []
        source = live.Source(case, mount=lambda d, entered=entered: entered.append(d))
        outcome = live.prepare_command(case, store=store, source=source)
        refused_cleanly(label, case, outcome, code, store=store, mount=mount)
        check(f"{label}: the mount was never entered", entered == [])

    def failing(error: BaseException) -> Callable[[Path], None]:
        def action(data_dir: Path) -> None:
            raise error

        return action

    case = fix.build()
    store = live.Store()
    mount = Mount(case, store, action=failing(tdm.TrainingDataMountError("record_missing")))
    outcome = live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
    refused_cleanly("E4 the mount refused (record_missing)", case, outcome, "record_missing", store=None)  # fmt: skip
    check(
        f"E4 ...after the first beat, and the refusal is the mount's own BLOCKED ({len(store.beats)})",
        len(store.beats) >= 1 and len(mount.calls) == 1,
    )

    case = fix.build()
    store = live.Store()

    def broken(case: fix.Case) -> list[Any]:
        splits = case.splits()
        first = splits[0]
        conversation = first.conversations[0]
        changed = type(conversation)(
            messages=[{"role": "assistant", "content": "no user turn"}],
            tool_schemas=conversation.tool_schemas,
        )
        return [
            cc.DatasetSplit(
                first.role, first.role_sha256, [changed, *first.conversations[1:]], first.rows
            ),  # fmt: skip
            *splits[1:],
        ]

    compiled: list[str] = []
    real_compile = tp.compile_axolotl_inputs

    def recording_compile(*args: Any, **kwargs: Any) -> Any:
        compiled.append("compile")
        return real_compile(*args, **kwargs)

    tp.compile_axolotl_inputs = recording_compile
    try:
        outcome = live.prepare_command(case, store=store, source=live.Source(case, splits=broken))
    finally:
        tp.compile_axolotl_inputs = real_compile
    exit_code, result = outcome
    check(
        f"E5 the TRAIN conversations are what is validated, before the compile ({compiled})",
        compiled == [],
    )
    check(
        f"E5 a refused training conversation: FAILED with the renderer's code, exit 3 "
        f"({exit_code} {result})",
        exit_code == cli.EXIT_BLOCKED
        and result.get("status") == "FAILED"
        and isinstance(result.get("code"), str)
        and listing(case.root) == []
        and len(store.beats) >= 1,
    )

    # the CPU parameter cap: judged on the verified base, after the mount
    case = fix.build()
    store = live.Store()
    saved_cap = tp.CPU_PROOF_MAX_PARAMETERS
    parameters = _parameters(fix.build())
    try:
        tp.CPU_PROOF_MAX_PARAMETERS = parameters  # type: ignore[misc]
        at_cap = live.prepare_command(case, store=store)
        check(
            f"E6 a base of exactly the cap ({parameters} parameters) is prepared ({at_cap[1]})",
            at_cap[1].get("status") == "PREPARED",
        )
        case = fix.build()
        tp.CPU_PROOF_MAX_PARAMETERS = parameters - 1  # type: ignore[misc]
        store = live.Store()
        outcome = live.prepare_command(case, store=store)
    finally:
        tp.CPU_PROOF_MAX_PARAMETERS = saved_cap  # type: ignore[misc]
    refused_cleanly(
        "E7 a base one parameter over the cap",
        case,
        outcome,
        "cpu_proof_not_eligible",
        status="FAILED",
        reason="base_model_too_large_for_cpu_proof",
    )
    check("E8 the shipped cap is 1,000,000 parameters", saved_cap == 1_000_000)

    # a compile refusal (Law 12 at the compiler: a held-out split is never compiled)
    case = fix.build()
    store = live.Store()

    def with_held_out(case: fix.Case) -> list[Any]:
        rows = fix.assignment_rows("final_qualification", 1)
        return [*case.splits(), fix.split("final_qualification", case.validation[:1], rows)]

    outcome = live.prepare_command(
        case, store=store, source=live.Source(case, splits=with_held_out)
    )
    exit_code, result = outcome
    check(
        f"E9 a held-out split handed to the compile is refused and nothing is left "
        f"({exit_code} {result})",
        exit_code == cli.EXIT_BLOCKED
        and result.get("status") in ("FAILED", "BLOCKED")
        and result.get("code") == "final_data_refused"
        and result.get("reason") == "held_out_split_never_mounted_for_training"
        and listing(case.root) == [],
    )

    # an unexpected error is not swallowed, and still leaves nothing
    case = fix.build()
    store = live.Store()
    mount = Mount(case, store, action=failing(RuntimeError("unexpected")))
    raised: BaseException | None = None
    try:
        live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
    except RuntimeError as error:
        raised = error
    check(
        f"E10 an unexpected error is raised, not reported as a result, and leaves nothing "
        f"({raised!r} {listing(case.root)})",
        raised is not None and str(raised) == "unexpected" and listing(case.root) == [],
    )


def _parameters(case: fix.Case) -> int:
    """The fixture base model's parameter count, read from its safetensors headers."""
    import math
    import struct

    job, _ = live.prepare(case)
    total = 0
    for path in sorted((job / "base").glob("*.safetensors")):
        raw = path.read_bytes()
        (length,) = struct.unpack("<Q", raw[:8])
        header = json.loads(raw[8 : 8 + length])
        total += sum(math.prod(t["shape"]) for name, t in header.items() if name != "__metadata__")
    return total


# -- F: beats -----------------------------------------------------------------------------------


def beat_suite() -> None:
    # a long mount is beaten on the lease's interval, from the first beat on
    case = fix.build()
    store = live.Store(interval_seconds=1, expiry_seconds=30)
    times: list[float] = []
    store.on_beat = lambda message: times.append(time.monotonic())
    mount = Mount(case, store, action=lambda d: time.sleep(3.6))
    started = time.monotonic()
    code, result = live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
    elapsed = time.monotonic() - started
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    check(
        f"F1 a 3.6 s mount at a 1 s interval is beaten at least 4 times and prepared "
        f"({len(times)} beats in {elapsed:.1f} s, {result.get('status')})",
        code == cli.EXIT_SUPPORTED and len(times) >= 4,
    )
    check(
        f"F2 no gap between beats reaches the lease's deadline margin ({[round(g, 2) for g in gaps]})",
        bool(gaps) and max(gaps) < 3.0,
    )
    seqs = [b.seq for b in store.beats]
    check(
        "F3 the beats' sequence numbers strictly increase and all bind this job and worker",
        seqs == sorted(set(seqs))
        and all(
            (str(b.project_id), str(b.job_id), b.worker_id) == (live.PROJECT, live.JOB, live.WORKER)
            for b in store.beats
        ),
    )

    # the lease is lost during the mount
    case = fix.build()
    store = live.Store(fail_after=2)
    compiled: list[str] = []
    real_compile = tp.compile_axolotl_inputs

    def recording_compile(*args: Any, **kwargs: Any) -> Any:
        compiled.append("compile")
        return real_compile(*args, **kwargs)

    mount = Mount(case, store, action=lambda d: time.sleep(4.0))
    tp.compile_axolotl_inputs = recording_compile  # type: ignore[assignment]
    try:
        started = time.monotonic()
        outcome = live.prepare_command(case, store=store, source=live.Source(case, mount=mount))
        elapsed = time.monotonic() - started
    finally:
        tp.compile_axolotl_inputs = real_compile  # type: ignore[assignment]
    refused_cleanly("F4 a lease lost during the mount", case, outcome, "lease_lost", status="FAILED")  # fmt: skip
    check(
        f"F5 ...the work was stopped before the compile ({compiled}) and only the accepted beats "
        f"were recorded ({len(store.beats)})",
        compiled == [] and len(store.beats) == 2,
    )

    # work that does not stop within the grace: the marker and directory stay
    case = fix.build()
    store = live.Store(fail_after=1)
    release = threading.Event()
    mount = Mount(case, store, action=lambda d: release.wait(20))
    saved_grace = tp.CANCEL_GRACE_SECONDS
    tp.CANCEL_GRACE_SECONDS = 0.3  # type: ignore[misc]
    try:
        exit_code, result = live.prepare_command(
            case, store=store, source=live.Source(case, mount=mount)
        )
        left = sorted(p.name for p in case.root.iterdir())
        descriptor = os.open(marker_of(case), os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock = "free"
        except OSError:
            lock = "held"
        finally:
            os.close(descriptor)
    finally:
        tp.CANCEL_GRACE_SECONDS = saved_grace  # type: ignore[misc]
        release.set()
    check(
        f"F7b ...and the command let go of the marker's lock when it returned ({lock})",
        lock == "free",
    )
    check(
        f"F6 work that does not stop in time: FAILED lease_lost, said so ({exit_code} {result})",
        exit_code == cli.EXIT_BLOCKED
        and result
        == {"status": "FAILED", "code": "lease_lost", "reason": "prepare_did_not_stop_in_time"},
    )
    check(
        f"F7 ...its directory and marker stay for an operator ({left})",
        left == sorted([case.config.config_sha256, case.config.config_sha256 + tp.MARKER_SUFFIX]),
    )
    check("F8 the shipped grace is 30 seconds", saved_grace == 30.0)

    # the lease is lost while the job is being compiled: nothing is handed to `run`
    case = fix.build()
    store = live.Store(fail_after=2)
    real_compile = tp.compile_axolotl_inputs

    def slow_compile(*args: Any, **kwargs: Any) -> Any:
        done = real_compile(*args, **kwargs)
        time.sleep(4.0)
        return done

    tp.compile_axolotl_inputs = slow_compile
    try:
        outcome = live.prepare_command(case, store=store)
    finally:
        tp.compile_axolotl_inputs = real_compile
    refused_cleanly(
        "F8b a lease lost while the compile finishes", case, outcome, "lease_lost", status="FAILED"
    )

    # `run` on the lease prepare bound: the same job proceeds, another job's is refused
    case = fix.build()
    store = live.Store()
    job, digest = live.prepare(case, store=store)
    check(
        f"F9 prepare bound the lease to this project, job and worker ({store.bound})",
        store.bound == (live.PROJECT, live.JOB, live.WORKER),
    )
    before = len(store.beats)
    code, result = live.run_command(job, digest, store=store, interpreter="/nonexistent/python")
    check(
        f"F10 `run` for the same job on the lease prepare bound proceeds to its own first beat "
        f"({result})",
        len(store.beats) > before and result.get("code") != "lease_not_found",
    )
    before = len(store.beats)
    code, result = live.run_command(job, digest, store=store, job_id=OTHER)
    check(
        f"F11 `run` for another job on that lease: BLOCKED lease_not_found, no beat ({result})",
        code == cli.EXIT_BLOCKED
        and result.get("code") == "lease_not_found"
        and len(store.beats) == before,
    )
    code, result = live.prepare_command(fix.build(), store=store, job_id=OTHER)
    check(
        f"F12 `prepare` for another job on that lease: BLOCKED lease_not_found, no beat ({result})",
        code == cli.EXIT_BLOCKED
        and result.get("code") == "lease_not_found"
        and len(store.beats) == before,
    )
    check(
        "F13 prepare beats through the one schedule `run` uses",
        tp.wait_beating is sv.wait_beating
        and sv.wait_beating is sv._wait
        and tp.wh.beating is tj.wh.beating,
    )


# -- G: the mount (P5a advisory F1) and check_sources -------------------------------------------


def mount_suite() -> None:
    def mounting(appears: Callable[[Path], None]) -> tuple[str | None, Path, Stores]:
        case = fix.build()
        stores = Stores(case)
        data = case.root / "job" / "data"
        data.parent.mkdir()
        stores.on_read = lambda: appears(data)
        got: str | None = None
        with patched(stores):
            mount = sql_source().resolve(PROJECT, EXPERIMENT).mount
            try:
                mount(data)
            except tdm.TrainingDataMountError as refused:
                got = refused.code
        return got, data, stores

    got, data, _ = mounting(lambda d: d.mkdir())
    check(
        f"G1 an EMPTY data/ that appears after the first check: mount_directory_exists ({got})",
        got == "mount_directory_exists",
    )
    check(
        f"G2 ...it is left exactly as it was (empty, not replaced) and no scratch remains "
        f"({listing(data.parent)})",
        listing(data.parent) == ["data"],
    )

    def with_file(d: Path) -> None:
        d.mkdir()
        (d / "theirs.txt").write_text("not the mount's")

    got, data, _ = mounting(with_file)
    check(
        f"G3 a non-empty data/ that appears: mount_directory_exists, untouched ({got} "
        f"{listing(data.parent)})",
        got == "mount_directory_exists"
        and listing(data.parent) == ["data", "data/theirs.txt"]
        and (data / "theirs.txt").read_text() == "not the mount's",
    )
    got, data, _ = mounting(lambda d: None)
    check(
        f"G4 with nothing in the way the mount is placed whole ({got} {listing(data.parent)})",
        got is None
        and listing(data.parent)
        == ["data", "data/train.jsonl", "data/validation.jsonl"],  # fmt: skip
    )
    check(
        "G5 the placed directory is private (0700)",
        (data.stat().st_mode & 0o777) == 0o700,
    )

    # the rename itself failing after the mount created data/: its own empty directory goes
    case = fix.build()
    stores = Stores(case)
    data = case.root / "job" / "data"
    data.parent.mkdir()
    real_rename = Path.rename

    def failing_rename(self: Path, target: Any) -> Any:
        if self.name.endswith(".mounting"):
            raise OSError("rename failed")
        return real_rename(self, target)

    got = None
    with patched(stores):
        mount = sql_source().resolve(PROJECT, EXPERIMENT).mount
        Path.rename = failing_rename  # type: ignore[method-assign]
        try:
            mount(data)
        except tdm.TrainingDataMountError as refused:
            got = refused.code
        finally:
            Path.rename = real_rename  # type: ignore[method-assign]
    check(
        f"G6 a failed rename: mount_write_failed and nothing left, the mount's own empty data/ "
        f"included ({got} {listing(data.parent)})",
        got == "mount_write_failed" and listing(data.parent) == [],
    )

    # a data/ that is already there (a dangling symlink included) is refused before any source
    # is checked or read
    for label, make in (
        ("G8 an existing data/ directory", lambda d: d.mkdir()),
        ("G9 a dangling symlink named data/", lambda d: d.symlink_to(d.parent / "nowhere")),
    ):
        case = fix.build()
        stores = Stores(case)
        data = case.root / "job" / "data"
        data.parent.mkdir()
        with patched(stores):
            mount = sql_source().resolve(PROJECT, EXPERIMENT).mount
            stores.calls.clear()
            make(data)
            got = None
            try:
                mount(data)
            except tdm.TrainingDataMountError as refused:
                got = refused.code
        check(
            f"{label}: mount_directory_exists before any source is checked or read "
            f"({got} {stores.names()})",
            got == "mount_directory_exists"
            and stores.names() == []
            and listing(data.parent) == ["data"],
        )

    case = fix.build()
    stores = Stores(case)
    with patched(stores):
        mounted = tdm.TrainingDataMount(
            FACTORY,
            organization_id=ORG,
            project_id=PROJECT,
            rows=stores.rows,
            role_sha256={},
            storage="STORAGE",
        )
        mappings = mounted.check_sources()
    check(
        f"G7 check_sources returns each source's mapping and reads no record ({mappings} "
        f"{stores.names()})",
        mappings == {fix.SOURCE_DATASET: "MAPPING"}
        and stores.names() == ["get_dataset", "resolve"]
        and listing(case.root) == [],
    )


def direct_suite() -> None:
    """What the entry point checks first, refused by `prepare_job` itself when called directly."""

    def direct(case: fix.Case, **over: Any) -> tp.PrepareOutcome:
        request = tp.PrepareRequest(
            organization_id=ORG,
            project_id=live.PROJECT,
            experiment_id=live.EXPERIMENT,
            job_id=live.JOB,
            lease_id=live.LEASE,
            holder_ref=live.HOLDER,
            worker_id=live.WORKER,
            workspace_root=over.pop("workspace_root", case.root),
            device=over.pop("device", "cpu"),
        )
        store = over.pop("store", None) or live.Store()
        source = over.pop("source", None) or live.Source(case)
        connection = over.pop("connection", lambda: fix.fx.CONNECTION)
        return tp.prepare_job(
            request,
            server_key=live.KEY,
            store=store,
            source=lambda: source,
            connection=connection,
            leased_device_uuid=lambda: live.DEVICE_UUID,
            profiles=lambda: None,
            fetch=case.store.fetch,
        )

    case = fix.build()
    outcome = direct(case, device="mps")
    check(
        f"I1 a device that is neither cpu nor cuda: BLOCKED device_invalid, nothing done ({outcome})",
        (outcome.status, outcome.code) == ("BLOCKED", "device_invalid")
        and listing(case.root) == [],
    )
    case = fix.build()
    outcome = direct(case, workspace_root=case.root / "missing")
    check(
        f"I2 a workspace that does not exist: BLOCKED workspace_unavailable, nothing created ({outcome})",
        (outcome.status, outcome.code, outcome.reason)
        == ("BLOCKED", "workspace_unavailable", "marker_not_creatable")
        and listing(case.root) == [],
    )
    case = fix.build()
    outcome = direct(case)
    check(
        f"I3 called directly with good inputs it prepares the job ({outcome.status})",
        outcome.status == "PREPARED" and outcome.ok,
    )

    # The pre-review's race (round 1): prepare B of the same lease opened A's marker while A was
    # still working; A then finished and removed its marker before B locked the file it had
    # opened. B must not take the unlinked file for a killed prepare's marker.
    def racing(
        unlink_marker: bool, new_marker: bool = False
    ) -> tuple[tp.PrepareOutcome, fix.Case, Mount, dict[str, Any]]:
        case = fix.build()
        first_store = live.Store()
        live.prepare(case, store=first_store)  # A: the job is PREPARED, its marker removed
        (job_dir(case) / "sentinel").write_text("written after A returned PREPARED")
        marker_of(case).write_text(owner_text(case))  # as B found it while A still held it
        before = snapshot(job_dir(case))
        store = live.Store()
        mount = Mount(case, store)
        real_complete, real_flock = tp._complete, fcntl.flock
        looks: list[int] = []

        def complete_once_unfinished(request: Any, directory: Path) -> str | None:
            looks.append(1)
            return None if len(looks) == 1 else real_complete(request, directory)

        def flock_after_a_finished(descriptor: int, operation: int) -> None:
            if unlink_marker:
                marker_of(case).unlink(missing_ok=True)  # A removes its marker right now
            if new_marker:
                # ...and another prepare of the same lease creates ITS marker at the path: the
                # same owner text, another file (B still holds the old one open).
                marker_of(case).write_text(owner_text(case))
            real_flock(descriptor, operation)

        tp._complete = complete_once_unfinished  # type: ignore[assignment]
        fcntl.flock = flock_after_a_finished  # type: ignore[assignment]
        try:
            outcome = direct(case, store=store, source=live.Source(case, mount=mount))
        finally:
            tp._complete = real_complete
            fcntl.flock = real_flock
        after = snapshot(job_dir(case))
        return outcome, case, mount, {"same": before == after, "beats": len(store.beats)}

    outcome, case, mount, seen = racing(unlink_marker=True)
    check(
        f"I4 the marker was removed between B's open and B's lock: BLOCKED prepare_in_progress "
        f"({outcome})",
        (outcome.status, outcome.code, outcome.reason)
        == ("BLOCKED", "prepare_in_progress", "marker_changed_while_it_was_taken"),
    )
    check(
        f"I5 ...the PREPARED directory is untouched (its sentinel included), never a second mount, "
        f"no beat ({seen} {mount.calls})",
        seen == {"same": True, "beats": 0} and mount.calls == [],
    )
    outcome, case, mount, seen = racing(unlink_marker=True, new_marker=True)
    check(
        f"I5b a NEW marker with the same owner text is at the path before B locks the old one: "
        f"BLOCKED prepare_in_progress ({outcome})",
        (outcome.status, outcome.code, outcome.reason)
        == ("BLOCKED", "prepare_in_progress", "marker_changed_while_it_was_taken"),
    )
    check(
        f"I5c ...the new marker and the directory are untouched, never a second mount, no beat "
        f"({seen} {mount.calls})",
        seen == {"same": True, "beats": 0}
        and mount.calls == []
        and marker_of(case).exists()
        and marker_of(case).read_text() == owner_text(case),
    )
    outcome, case, mount, seen = racing(unlink_marker=False)
    check(
        f"I6 the directory was completed between B's first look and B's lock: ALREADY_PREPARED "
        f"under the lock, never redone ({outcome.status})",
        outcome.status == "ALREADY_PREPARED"
        and outcome.job_directory == str(job_dir(case))
        and outcome.inputs_sha256
        == hashlib.sha256((job_dir(case) / "axolotl" / "compiled.json").read_bytes()).hexdigest(),
    )
    check(
        f"I7 ...untouched, never a second mount, no beat, and the marker it took is gone "
        f"({seen} {mount.calls})",
        seen == {"same": True, "beats": 0} and mount.calls == [] and not marker_of(case).exists(),
    )

    # A directory that appears after this prepare took its marker is not this prepare's: it is
    # refused by FTF-0706's exclusive mkdir and must be left exactly as it is.
    case = fix.build()

    def connection_then_foreign_directory() -> Any:
        job_dir(case).mkdir()
        (job_dir(case) / "theirs.txt").write_text("not this prepare's")
        return fix.fx.CONNECTION

    outcome = direct(case, connection=connection_then_foreign_directory)
    check(
        f"I8 a directory that appeared after the marker was taken: BLOCKED workspace_unavailable "
        f"({outcome})",
        (outcome.status, outcome.code) == ("BLOCKED", "workspace_unavailable"),
    )
    check(
        f"I9 ...and it is left exactly as it was; only this prepare's marker is gone "
        f"({listing(case.root)})",
        listing(case.root) == [case.config.config_sha256, case.config.config_sha256 + "/theirs.txt"]
        and (job_dir(case) / "theirs.txt").read_text() == "not this prepare's",
    )


# -- H: wiring ----------------------------------------------------------------------------------


def wiring_suite() -> None:
    parser = cli._parser()
    args = parser.parse_args(
        [
            "training-job", "prepare", "--organization-id", "o", "--project-id", "p",
            "--experiment-id", "e", "--job-id", "j", "--lease-id", "l", "--holder-ref", "h",
            "--worker-id", "w", "--artifact-bucket", "b", "--tenant-key-prefix", "t/",
            "--device", "cpu",
        ]
    )  # fmt: skip
    check(
        "H1 `training-job prepare` is handled by _training_job_prepare",
        args.handler is cli._training_job_prepare and args.work_dir is None,
    )
    check(
        "H2 in production the stored job is read from the database and no fetch is substituted",
        cli.JOB_SOURCE is cli._sql_job_source and cli.ARTIFACT_FETCH is None,
    )
    check(
        "H3 prepare_job's own fetch default is the boundary-routed base-artifact fetch",
        inspect.signature(tp.prepare_job).parameters["fetch"].default is bal._fetch_in_boundary,
    )
    check("H4 without SOVRA_DATABASE_URL there is no job store", cli._sql_job_source({}, ORG) is None)  # fmt: skip
    import workers.training.auto_input_recording as recording

    saved = recording.session_factory_from_environment
    recording.session_factory_from_environment = lambda environ: FACTORY  # type: ignore[assignment]
    try:
        source = cli._sql_job_source({"SOVRA_DATABASE_URL": "postgresql+psycopg://x/y"}, ORG)
    finally:
        recording.session_factory_from_environment = saved
    check(
        "H5 with a database the job store is SqlJobSource for this organization",
        isinstance(source, tp.SqlJobSource) and (source._factory, source._org) == (FACTORY, ORG),
    )
    check(
        "H6 ...and with no SOVRA_UPLOAD_S3_* variables it has no dataset storage",
        source._storage() is None,
    )
    upload = {
        "SOVRA_DATABASE_URL": "postgresql+psycopg://x/y",
        "SOVRA_UPLOAD_S3_ENDPOINT": "http://uploads.internal:8333",
        "SOVRA_UPLOAD_S3_BUCKET": "sovra-uploads",
        "SOVRA_UPLOAD_S3_ACCESS_KEY": fix.fx.CONNECTION.credentials.access_key,
        "SOVRA_UPLOAD_S3_SECRET_KEY": fix.fx.CONNECTION.credentials.secret_key,
    }
    recording.session_factory_from_environment = lambda environ: FACTORY  # type: ignore[assignment]
    try:
        configured = cli._sql_job_source(upload, ORG)._storage()
        partly = cli._sql_job_source(
            {k: v for k, v in upload.items() if k != "SOVRA_UPLOAD_S3_BUCKET"}, ORG
        )._storage()
    finally:
        recording.session_factory_from_environment = saved
    endpoint: Any = getattr(getattr(configured, "client", None), "_endpoint", None)
    check(
        f"H6b with the SOVRA_UPLOAD_S3_* variables its dataset storage is the upload store's "
        f"bucket and client ({type(configured).__name__} {getattr(configured, 'bucket', None)} "
        f"{endpoint})",
        type(configured).__name__ == "DatasetObjectStorage"
        and configured.bucket == "sovra-uploads"
        and endpoint is not None
        and (endpoint.scheme, endpoint.host, endpoint.port) == ("http", "uploads.internal", 8333),
    )
    check("H6c ...and partly configured it has none", partly is None)
    import app.datasets.dataset_object_source as object_source
    from app.datasets.direct_object_storage_upload import UploadStorageSettings

    reads: list[tuple[str, str]] = []

    class Client:
        def stream_object_windows(self, bucket: str, key: str, **_kw: Any) -> Iterator[bytes]:
            reads.append((bucket, key))
            yield b"abc"

    the_client = Client()
    saved_client = UploadStorageSettings.client
    UploadStorageSettings.client = lambda self: the_client  # type: ignore[method-assign,assignment,return-value]
    recording.session_factory_from_environment = lambda environ: FACTORY  # type: ignore[assignment]
    try:
        built = cli._sql_job_source(upload, ORG)._storage()
    finally:
        recording.session_factory_from_environment = saved
        UploadStorageSettings.client = saved_client  # type: ignore[method-assign]
    got_bytes = (
        b"".join(object_source._stream(built, "datasets/train.jsonl", 3))
        if type(built).__name__ == "DatasetObjectStorage"
        else None
    )
    check(
        f"H6d the storage the entry point builds holds the settings' own client and bucket, and "
        f"a read goes to that bucket through that client ({built} {reads} {got_bytes!r})",
        type(built).__name__ == "DatasetObjectStorage"
        and built.client is the_client
        and built.bucket == "sovra-uploads"
        and reads == [("sovra-uploads", "datasets/train.jsonl")]
        and got_bytes == b"abc",
    )
    case = fix.build()
    stores = Stores(case)
    with patched(stores):
        try:
            source.resolve(PROJECT, EXPERIMENT)
            got = None
        except tp.PrepareRefused as refused:
            got = refused.code
    check(f"H7 ...so the job is refused storage_not_configured ({got})", got == "storage_not_configured")  # fmt: skip
    check(
        "H8 the lease read and the first beat are `training-job run`'s own",
        "tj._lease_facts(request, store)" in inspect.getsource(tp.prepare_job)
        and "tj._first_beat(request, store, server_key, facts)"
        in inspect.getsource(tp.prepare_job),
    )
    # The stores the entry point REALLY builds have every method the commands call on them
    # (FTF-R003-P5b: `training-job run` called `store.recorder` on a store that had none, and
    # no proof saw it because the real-launch proof used a double of the store).
    import re

    environ = {"SOVRA_DATABASE_URL": "postgresql+psycopg://nobody@127.0.0.1:1/none"}
    real_store = cli._sql_heartbeat_store(environ, ORG, b"k" * 32)
    protocol = {
        name
        for name, value in vars(tj.LeaseFactsPort).items()
        if callable(value) and not name.startswith("_")
    } | set(tj.LeaseFactsPort.__annotations__)
    called: set[str] = set()
    for function in (tj.run_compiled_job, tj._lease_facts, tj._first_beat, tp.prepare_job):
        called |= set(re.findall(r"\bstore\.(\w+)", inspect.getsource(function)))
    called.add("beat")  # the Heartbeater's port call
    missing = sorted(name for name in called | protocol if not hasattr(real_store, name))
    check(
        f"H10 the heartbeat store the entry point builds ({type(real_store).__name__}) has every "
        f"method `run` and `prepare` call on it (missing {missing}; called {sorted(called)})",
        type(real_store).__name__ == "SqlHeartbeatStore"
        and missing == []
        and {"lease", "binding", "recorder", "settings", "beat"} <= called,
    )
    check(
        f"H11 ...and the commands call nothing outside the store's declared port "
        f"({sorted(called - protocol)})",
        called <= protocol,
    )
    saved_factory = recording.session_factory_from_environment
    recording.session_factory_from_environment = lambda environ: FACTORY  # type: ignore[assignment]
    try:
        real_profiles = cli._sql_hardware_profiles(environ, ORG)
        real_source = cli._sql_job_source(environ, ORG)
    finally:
        recording.session_factory_from_environment = saved_factory
    real_leases = cli._sql_lease_store(environ, ORG)
    check(
        "H12 the profile reader, the lease store and the job store the entry point builds have "
        "the methods the commands call (`leased_profile`, `get`, `resolve`)",
        callable(getattr(real_profiles, "leased_profile", None))
        and callable(getattr(real_leases, "get", None))
        and callable(getattr(real_source, "resolve", None))
        and set(vars(tj.HardwareProfiles)) >= {"leased_profile"}
        and set(vars(tp.JobSource)) >= {"resolve"},
    )
    # FTF-R003-P5b's fix, without a database: the REAL `SqlHeartbeatStore.recorder` and the REAL
    # `record_trainer`, over a session double that keeps what reaches the insert and the audit.
    from workers.training import heartbeat_binding as hb
    from workers.training.process_identity import TrainerIdentity

    import app.compute.lease_trainer_store as trainer_store
    from app.compute.lease_heartbeat_store import HeartbeatSettings

    class Session:
        def __init__(self) -> None:
            self.added: list[Any] = []
            self.nested = 0

        @contextlib.contextmanager
        def begin_nested(self) -> Iterator[None]:
            self.nested += 1
            yield

        def add(self, row: Any) -> None:
            self.added.append(row)

        def flush(self) -> None:
            return None

    session = Session()
    opened: list[tuple[Any, Any]] = []
    audits: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Iterator[Any]:
        opened.append((factory, context.organization_id))
        yield session

    lease_id = uuid.uuid4()
    host, boot = "ab" * 32, "01234567-89ab-cdef-0123-456789abcdef"
    identity = TrainerIdentity(
        host_id=host, boot_id=boot, pgid=4242, leader_pid=4242, leader_start_ticks=99
    )
    sql_store = hb.SqlHeartbeatStore(
        FACTORY, ORG, settings=HeartbeatSettings(), server_key=None, request_id="request-9"
    )
    saved_scope, saved_audit = hb.tenant_scoped_session_for, trainer_store.write_audit_event
    hb.tenant_scoped_session_for = scoped  # type: ignore[assignment]
    trainer_store.write_audit_event = lambda s, **kw: audits.append(kw)  # type: ignore[assignment]
    try:
        record = sql_store.recorder(lease_id, holder_ref="Holder-9", fencing_epoch=7)
        try:
            answered = record(identity) if callable(record) else "no recorder"
        except hb.HeartbeatRefused as refused:
            answered = f"refused {refused}"
    finally:
        hb.tenant_scoped_session_for, trainer_store.write_audit_event = saved_scope, saved_audit
    row = session.added[0] if len(session.added) == 1 else None
    written = row and (
        type(row).__name__,
        row.lease_id,
        row.organization_id,
        row.holder_ref,
        row.fencing_epoch,
        row.host_id,
        row.boot_id,
        row.pgid,
        row.leader_pid,
        row.leader_start_ticks,
    )
    check(
        f"H13 the real store's recorder writes one trainer row for exactly the holder and epoch "
        f"it was given, in this store's organization and session factory ({answered} {written} {opened})",
        callable(record)
        and answered is None
        and written == ("LeaseTrainerRow", lease_id, ORG, "Holder-9", 7, host, boot, 4242, 4242, 99)
        and session.nested == 1
        and opened == [(FACTORY, ORG)],
    )
    check(
        f"H14 ...audited as the worker with this store's request id ({audits})",
        len(audits) == 1
        and (audits[0]["organization_id"], audits[0]["actor_type"], audits[0]["request_id"])
        == (ORG, "worker", "request-9")
        and audits[0]["resource_id"] == str(lease_id)
        and audits[0]["details"] == {"fencing_epoch": 7, "pgid": 4242},
    )
    check(
        "H9 the old stage is gone",
        not (ROOT / "workers" / "training" / "training_run.py").exists(),
    )


def work_thread_suite() -> None:
    """`_Work` on its own, each wait bounded here: a start that never starts, a run that never
    runs and an inverted wait fail in seconds (the command itself would wait for ever)."""
    import subprocess

    def waited(work: Any, timeout: float) -> object:
        try:
            return work.wait(timeout)
        except subprocess.TimeoutExpired:
            return "timeout"

    work = tp._Work(lambda w: "digest")
    work.start()
    answer = waited(work, 5.0)
    check(
        f"W1 a started work runs its body and reports it: wait is 0, the digest is the body's, "
        f"done and began_or_done are set ({answer} {work.digest})",
        answer == 0
        and work.digest == "digest"
        and work.error is None
        and work.done(0)
        and work.began_or_done.is_set(),
    )
    release = threading.Event()
    slow = tp._Work(lambda w: str(release.wait(10.0)))
    slow.start()
    early = waited(slow, 0.2)
    not_done = slow.done(0)
    release.set()
    late = waited(slow, 5.0)
    check(
        f"W2 a wait on unfinished work times out and says so; once the body ends it is 0 "
        f"({early} {not_done} {late})",
        early == "timeout" and not_done is False and late == 0 and slow.digest == "True",
    )
    failure = ValueError("x")

    def fails(w: Any) -> str:
        raise failure

    broken = tp._Work(fails)
    broken.start()
    answer = waited(broken, 5.0)
    check(
        f"W3 a body that raises is handed over, not lost ({answer} {broken.error!r})",
        answer == 0 and broken.error is failure and broken.digest is None,
    )
    if FAILURES:
        # Every later suite waits on this thread through the command: stop here, typed.
        print("\n".join(FAILURES))
        sys.exit(1)


def main() -> None:
    logging.disable(logging.CRITICAL)
    work_thread_suite()
    exact_suite()
    happy_suite()
    before_work_suite()
    source_suite()
    directory_suite()
    after_beat_suite()
    beat_suite()
    mount_suite()
    direct_suite()
    wiring_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} training-job prepare: all checks passed")


if __name__ == "__main__":
    main()
