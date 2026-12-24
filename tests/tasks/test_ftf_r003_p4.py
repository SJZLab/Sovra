#!/usr/bin/env python3
# ci-extra: axolotl
"""FTF-R003-P4: `python -m workers.training training-job run` -- one compiled job run under its
device lease, through the worker's real entry point (`workers.training.__main__.main`).

Proven here (CPU stand-in trainer; the real Axolotl CPU run through the same command is
tests/integration/test_ftf_r003_p4_real_run.py, the real lease and heartbeat store
tests/integration/test_ftf_r003_p4_lease.py):

  - inputs: the compile writes `axolotl/compiled.json`; `load_compiled_inputs` rebuilds the job only
    when the manifest hashes to the recorded `--inputs-sha256` and every file it names is
    unchanged; a missing, changed or extra file, a rewritten manifest, a renamed job directory,
    a symlink and a relative path are refused before anything runs;
  - the lease: every refusal is BLOCKED with nothing launched; an unknown lease and one of another
    provider, holder, organization or project answer exactly alike (`lease_not_found`); a lease
    not ACTIVE, an unresolved key, no store and an unconfirmed first beat are refused; the beats
    are real signed beats bound to the request's organization, project, job, worker and the
    lease's fencing epoch, sent while the trainer runs;
  - the device: `cuda` without the worker's stored qualified profile for the leased device is
    `profile_missing`;
  - the run: COMPLETED with its receipt; a second run on a complete publication does nothing
    (`ALREADY_PUBLISHED`); with the later published files gone it resumes from the latest intact
    published checkpoint (generation 2); with none intact it is refused; a lease lost while the
    trainer runs ends it FAILED `lease_lost` with nothing published.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest.mock
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps" / "api"))
_spec = importlib.util.spec_from_file_location(
    "ftf_r003_p3_task", ROOT / "tests" / "tasks" / "test_ftf_r003_p3.py"
)
assert _spec is not None and _spec.loader is not None
t3: Any = importlib.util.module_from_spec(_spec)
sys.modules["ftf_r003_p3_task"] = t3
_spec.loader.exec_module(t3)  # helpers only; its suites do not run
t2 = t3.t2

from packages.component_contracts.lease_heartbeat import verify_heartbeat  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import training_job as tj  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402
from workers.training.adapters.axolotl_adapter import config_compiler as cc  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor as sv  # noqa: E402

CID = "FTF-R003-P4"
FAILURES: list[str] = []
KEY = b"k" * 48
ORG = "aaaaaaaa-1111-4111-8111-111111111111"
PROJECT = "bbbbbbbb-2222-4222-8222-222222222222"
JOB = "33333333-3333-4333-8333-333333333333"
LEASE = "44444444-4444-4444-8444-444444444444"
OTHER_PROJECT = "55555555-5555-4555-8555-555555555555"
HOLDER = "holder-1"
WORKER = "worker-1"


def check(description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


def publication_named(job: Path, result: dict[str, Any]) -> bool:
    """FTF-R003-P4-F3: the receipt names the publication by hash -- read only once the run says
    COMPLETED and the publication exists. A run that did not complete has no publication to hash:
    the check fails, the proof never crashes on a missing file."""
    if result.get("status") != "COMPLETED":
        return False
    publication = job / "publication.json"
    if not publication.is_file():
        return False
    receipt = result.get("receipt")
    return isinstance(receipt, dict) and receipt.get("publication_sha256") == t2.sha(publication)


def publication_named_suite() -> None:
    import tempfile

    job = Path(tempfile.mkdtemp(prefix="ftfr003p4f3-"))

    def named(result: dict[str, Any]) -> object:
        try:
            return publication_named(job, result)
        except Exception as exc:  # noqa: BLE001 -- a crash is the fault this suite pins
            return exc

    cases: list[tuple[str, dict[str, Any]]] = [
        ("a FAILED run, no publication", {"status": "FAILED", "receipt": {}}),
        ("a BLOCKED run, no publication", {"status": "BLOCKED"}),
        (
            "a run claiming COMPLETED with no publication",
            {"status": "COMPLETED", "receipt": {"publication_sha256": "x"}},
        ),
    ]
    for label, result in cases:
        check(
            f"F3: {label} -> not named, never a crash ({named(result)!r})", named(result) is False
        )
    (job / "publication.json").write_text('{"generation": 1}', "ascii")
    digest = t2.sha(job / "publication.json")
    check(
        "F3: a COMPLETED run whose receipt names the publication's hash -> named",
        named({"status": "COMPLETED", "receipt": {"publication_sha256": digest}}) is True,
    )
    wrong: list[tuple[str, dict[str, Any]]] = [
        ("another hash", {"status": "COMPLETED", "receipt": {"publication_sha256": "0" * 64}}),
        ("no receipt", {"status": "COMPLETED"}),
        ("a receipt that is not an object", {"status": "COMPLETED", "receipt": [digest]}),
        (
            "the right hash on a run that did not complete",
            {"status": "FAILED", "receipt": {"publication_sha256": digest}},
        ),
        (
            "the right hash with a status that only resembles COMPLETED",
            {"status": "completed", "receipt": {"publication_sha256": digest}},
        ),
        (
            "the right hash with COMPLETED padded",
            {"status": " COMPLETED", "receipt": {"publication_sha256": digest}},
        ),
    ]
    for label, result in wrong:
        check(f"F3: {label} -> not named ({named(result)!r})", named(result) is False)
    (job / "publication.json").unlink()
    (job / "publication.json").mkdir()
    check(
        "F3: a publication path that is not a file -> not named, never a crash",
        named({"status": "COMPLETED", "receipt": {"publication_sha256": digest}}) is False,
    )


def expect(label: str, action: Callable[[], object], code: str, reason: str | None = None) -> None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        got = getattr(exc, "code", type(exc).__name__)
        check(f"{label}: {code} (got {got})", got == code)
        if reason is not None:
            said = getattr(exc, "reason", None)
            check(f"{label}: reason {reason} (got {said})", said == reason)
        return
    check(f"{label}: {code} (got no refusal)", False)


# -- the heartbeat store: the real signature check, the real binding rule -----------------------


class Store:
    """The heartbeat store as the command sees it (`SqlHeartbeatStore`'s `lease` / `beat` /
    `settings`). Every token is verified with the server's own `verify_heartbeat`; like the real
    store, the first accepted beat binds the lease to its project, job and worker and a later
    beat for another is `worker_mismatch`; `fail_after` beats it answers `lease_not_active`."""

    def __init__(
        self,
        *,
        facts: Any = None,
        bound: tuple[str, str, str] | None = None,
        refuse: str | None = None,
        fail_after: int | None = None,
        refuse_record: str | None = None,
    ) -> None:
        self.facts = facts or SimpleNamespace(
            provider="local_nvidia",
            resource_id=None,
            holder_ref=HOLDER,
            fencing_epoch=7,
            state="active",
        )
        self.settings = SimpleNamespace(interval_seconds=1, expiry_seconds=3)
        self.bound = bound
        self.refuse = refuse
        self.fail_after = fail_after
        self.beats: list[Any] = []
        self.asked: list[uuid.UUID] = []
        self.refuse_record = refuse_record
        self.recorded: list[tuple[uuid.UUID, str, int, Any]] = []

    def recorder(
        self, lease_id: uuid.UUID, *, holder_ref: str, fencing_epoch: int
    ) -> Callable[[Any], None]:
        def record(identity: Any) -> None:
            if self.refuse_record is not None:
                raise wh.HeartbeatRefused(self.refuse_record)
            self.recorded.append((lease_id, holder_ref, fencing_epoch, identity))

        return record

    def lease(self, lease_id: uuid.UUID) -> Any:
        self.asked.append(lease_id)
        if isinstance(self.facts, BaseException):
            raise self.facts
        return self.facts

    def binding(self, lease_id: uuid.UUID) -> tuple[str, str, str] | None:
        self.asked.append(lease_id)
        return self.bound

    def record_run_metrics(self, lease_id: uuid.UUID, **written: Any) -> int:
        """FTF-0711-P1: the run's metrics as the real store would receive them; `refuse_metrics`
        answers with that store code instead (nothing kept)."""
        refusal = getattr(self, "refuse_metrics", None)
        if refusal is not None:
            raise wh.HeartbeatRefused(refusal)
        if not hasattr(self, "metrics_written"):
            self.metrics_written: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.metrics_written.append((lease_id, written))
        end = 1 if written.get("end_step") is not None else 0
        return len(written["train"]) + len(written["evals"]) + len(written["memory"]) + end

    def beat(self, token: str) -> Any:
        message = verify_heartbeat(token, KEY)
        if self.refuse is not None:
            raise wh.HeartbeatRefused(self.refuse)
        if self.fail_after is not None and len(self.beats) >= self.fail_after:
            raise wh.HeartbeatRefused("lease_not_active")
        binding = (str(message.project_id), str(message.job_id), message.worker_id)
        if self.bound is None:
            self.bound = binding
        elif self.bound != binding:
            raise wh.HeartbeatRefused("worker_mismatch")
        self.beats.append(message)
        return "accepted"


class Profiles:
    def __init__(self, gpu: Any = None) -> None:
        self.gpu = gpu
        self.asked: list[tuple[str, str]] = []

    def leased_profile(self, worker_id: str, device_uuid: str) -> Any:
        self.asked.append((worker_id, device_uuid))
        return self.gpu


class RecordingPackager:
    """The run's final adapter packager (FTF-0715-P3, `training_job.JobPackager`) where this proof
    is about the lease and the run: it records each call and registers nothing. The package
    itself is FTF-0715-P3's proof (tests/tasks/test_ftf_0715_p3.py)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def check(self, job: Any, request: Any) -> None:
        self.calls.append("check")

    def package(self, job: Any, request: Any) -> dict[str, Any]:
        self.calls.append("package")
        return {"model_version_id": "recorded-by-the-packager-double"}


def run_command(
    job: Path,
    digest: str,
    *,
    store: Any = None,
    key: Any = KEY,
    interpreter: str = "",
    device: str = "cpu",
    profiles: Any = None,
    device_uuid: str | None = "GPU-leased",
    **over: str,
) -> tuple[int, dict[str, Any]]:
    flags = {
        "--job-directory": str(job),
        "--inputs-sha256": digest,
        "--organization-id": ORG,
        "--project-id": PROJECT,
        "--job-id": JOB,
        "--lease-id": LEASE,
        "--holder-ref": HOLDER,
        "--worker-id": WORKER,
        "--device": device,
    }
    flags.update({f"--{k.replace('_', '-')}": v for k, v in over.items()})
    argv = ["training-job", "run"] + [x for pair in flags.items() for x in pair]
    lease_rows = SimpleNamespace(get=lambda _id: SimpleNamespace(device_uuid=device_uuid))
    patches: dict[str, Any] = {
        "BYOC_IDENTITY_KEY": lambda environ: key,
        "HEARTBEAT_STORE": lambda environ, org, server_key: store,
        "LEASE_STORE": lambda environ, org: lease_rows,
        "HARDWARE_PROFILES": lambda environ, org: profiles,
        "TRAINING_INTERPRETER": lambda: interpreter,
        # FTF-0715-P3: the run's adapter packager; the package itself is FTF-0715-P3's proof.
        "ADAPTER_PACKAGER": lambda environ: RecordingPackager(),
    }
    saved = {name: getattr(cli, name) for name in patches}
    out, err = io.StringIO(), io.StringIO()
    try:
        for name, value in patches.items():
            setattr(cli, name, value)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, env={})
    finally:
        for name, value in saved.items():
            setattr(cli, name, value)
    text = out.getvalue().strip()
    return code, (json.loads(text) if text else {"stderr": err.getvalue()})


def launches(record: Path) -> list[str]:
    path = record / "launches"
    return path.read_text().splitlines() if path.exists() else []


def compiled() -> tuple[Any, Path, str]:
    _case, comp, job = t2.compiled_job()
    return comp, job, cc.inputs_sha256(comp)


# -- inputs -------------------------------------------------------------------------------------


def inputs_suite() -> None:
    comp, job, digest = compiled()
    manifest = job / "axolotl" / "compiled.json"
    check("the compile writes its manifest", manifest.is_file())
    check(
        "inputs_sha256 is the manifest's sha256",
        digest == hashlib.sha256(manifest.read_bytes()).hexdigest(),
    )
    job_read = cc.load_compiled_inputs(job, digest)
    loaded, seconds = job_read.inputs, job_read.max_wall_clock_seconds
    check(
        "a compile that was not told its owner records none",
        (job_read.organization_id, job_read.project_id) == (None, None),
    )
    check(
        "the loaded job is the compiled one",
        (loaded.config_path, loaded.config_sha256, loaded.training_config_sha256)
        == (comp.config_path, comp.config_sha256, comp.training_config_sha256)
        and loaded.datasets == comp.datasets
        and dict(loaded.config) == dict(comp.config)
        and dict(loaded.effective_hyperparameters) == dict(comp.effective_hyperparameters)
        and dict(loaded.dependency_tuple) == dict(comp.dependency_tuple),
    )
    budget = json.loads(manifest.read_text())["max_wall_clock_seconds"]
    check("the budget is the compiled one", seconds == budget and seconds > 0)
    resume = job / "axolotl" / "resume-4.yml"
    resume.write_text("{}\n")
    check(
        "a resume config written later belongs",
        cc.load_compiled_inputs(job, digest).inputs.config_sha256 == comp.config_sha256,
    )
    resume.unlink()

    expect(
        "another digest",
        lambda: cc.load_compiled_inputs(job, "0" * 64),
        "inputs_tampered",
        "manifest_differs_from_recorded_digest",
    )
    try:
        cc.load_compiled_inputs(job, "0" * 64)
        state = None
    except cc.AxolotlConfigError as refused:
        state = refused.state
    check("an inputs refusal is BLOCKED (nothing ran), not FAILED", state == "blocked")
    expect(
        "the digest in upper case",
        lambda: cc.load_compiled_inputs(job, digest.upper()),
        "inputs_tampered",
    )
    expect(
        "a relative job directory",
        lambda: cc.load_compiled_inputs(Path(os.path.relpath(job)), digest),
        "inputs_missing",
    )

    def edited(edit: Callable[[Path], object], code: str, reason: str, label: str) -> None:
        _c, j, d = compiled()
        edit(j)
        expect(label, lambda: cc.load_compiled_inputs(j, d), code, reason)

    edited(
        lambda j: (j / "axolotl" / "compiled.json").unlink(),
        "inputs_missing",
        "compiled_inputs_not_found",
        "manifest missing",
    )
    edited(
        lambda j: shutil.rmtree(j / "axolotl"),
        "inputs_missing",
        "compiled_inputs_not_found",
        "compile directory missing",
    )
    edited(
        lambda j: (j / "axolotl" / "train.jsonl").write_text("[]\n"),
        "inputs_tampered",
        "compiled_file_changed",
        "a dataset file changed",
    )
    edited(
        lambda j: (j / "axolotl" / "config.yml").write_text("{}\n"),
        "inputs_tampered",
        "compiled_file_changed",
        "the config changed",
    )
    edited(
        lambda j: (j / "axolotl" / "validation.jsonl").unlink(),
        "inputs_missing",
        "compiled_file_missing",
        "a dataset file missing",
    )
    edited(
        lambda j: (j / "axolotl" / "extra.jsonl").write_text("{}\n"),
        "inputs_tampered",
        "file_the_compile_never_wrote",
        "a file the compile never wrote",
    )
    edited(
        lambda j: (j / "axolotl" / "Train.jsonl").write_text("{}\n"),
        "inputs_tampered",
        "file_the_compile_never_wrote",
        "a file whose name differs from the compile's only in case",
    )
    edited(
        lambda j: (j / "axolotl" / "resume-04.yml").write_text("{}\n"),
        "inputs_tampered",
        "file_the_compile_never_wrote",
        "a resume config name the supervisor never writes",
    )

    def swap_config(j: Path) -> None:
        config = j / "axolotl" / "config.yml"
        moved = j / "config-target.yml"
        config.rename(moved)
        config.symlink_to(moved)

    edited(swap_config, "inputs_missing", "compiled_file_missing", "the config is a symlink")

    # The manifest and a file rewritten together: consistent with each other, not with the digest.
    _c, j, d = compiled()
    train = j / "axolotl" / "train.jsonl"
    train.write_text(train.read_text().splitlines()[0] + "\n")
    document = json.loads((j / "axolotl" / "compiled.json").read_text())
    document["datasets"][0]["sha256"] = hashlib.sha256(train.read_bytes()).hexdigest()
    (j / "axolotl" / "compiled.json").write_text(json.dumps(document))
    expect(
        "the manifest rewritten with the file",
        lambda: cc.load_compiled_inputs(j, d),
        "inputs_tampered",
        "manifest_differs_from_recorded_digest",
    )
    # The same compiled files under another job's directory name.
    _c, j, d = compiled()
    moved = j.parent / ("f" * 64)
    shutil.copytree(j, moved, symlinks=True)
    expect(
        "the compiled job under another config's directory",
        lambda: cc.load_compiled_inputs(moved, d),
        "inputs_tampered",
        "job_directory_is_not_this_config",
    )
    # Manifest values of the wrong type or shape never rebuild a job.
    for label, change in (
        ("a non-float budget", lambda m: m.__setitem__("max_wall_clock_seconds", 900)),
        ("a zero budget", lambda m: m.__setitem__("max_wall_clock_seconds", 0.0)),
        ("another format", lambda m: m.__setitem__("format", 2)),
        ("a boolean format", lambda m: m.__setitem__("format", True)),
        ("another config file", lambda m: m["config"].__setitem__("file", "other.yml")),
        ("datasets reordered", lambda m: m["datasets"].reverse()),
        ("an upper-case organization id", lambda m: m.__setitem__("organization_id", ORG.upper())),
        ("a project id that is not a UUID", lambda m: m.__setitem__("project_id", "p")),
        ("no datasets key", lambda m: m.pop("datasets")),
    ):
        _c, j, _d = compiled()
        path = j / "axolotl" / "compiled.json"
        document = json.loads(path.read_text())
        change(document)
        path.write_text(json.dumps(document))
        expect(
            f"manifest with {label} (digest recorded for it)",
            functools_partial(cc.load_compiled_inputs, j, t2.sha(path)),
            "inputs_tampered",
            "manifest_unreadable",
        )


def _broken_publication() -> tuple[Path, str]:
    """A compiled job whose publication has no intact checkpoint left (resume_incompatible)."""
    _c, job, digest = compiled()
    out = job / "output"
    t2.supervise(
        _c, job, t3.trainer(t2.synthetic_output(t3.scratch("syn") / "o"), out, t3.scratch("r"))
    )
    shutil.rmtree(out)
    return job, digest


def functools_partial(fn: Callable[..., object], *args: object) -> Callable[[], object]:
    return lambda: fn(*args)


# -- the lease ----------------------------------------------------------------------------------


def lease_suite() -> None:
    record = t3.scratch("rec")
    comp, job, digest = compiled()
    source = t2.synthetic_output(t3.scratch("syn") / "output")
    interp = t3.trainer(source, job / "output", record)

    def refused(label: str, code: str, **kwargs: Any) -> dict[str, Any]:
        exit_code, result = run_command(job, digest, interpreter=interp, **kwargs)
        check(
            f"{label}: BLOCKED {code} (got {result})",
            exit_code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and result.get("code") == code,
        )
        check(f"{label}: nothing launched", launches(record) == [])
        check(
            f"{label}: nothing written in the job",
            not (job / "output").exists() and not (job / "publication.json").exists(),
        )
        return result

    def facts(**change: Any) -> Any:
        base = {
            "provider": "local_nvidia",
            "resource_id": None,
            "holder_ref": HOLDER,
            "fencing_epoch": 7,
            "state": "active",
        }
        base.update(change)
        return SimpleNamespace(**base)

    not_found = [
        refused(
            "an unknown lease (or another organization's: row-level security)",
            "lease_not_found",
            store=Store(facts=wh.HeartbeatRefused("lease_not_found")),
        ),
        refused(
            "another provider's lease",
            "lease_not_found",
            store=Store(facts=facts(provider="byoc_kubernetes")),
        ),
        refused(
            "a lease with a resource (a BYOC Job)",
            "lease_not_found",
            store=Store(facts=facts(resource_id="job-1")),
        ),
        refused(
            "another holder's lease", "lease_not_found", store=Store(facts=facts(holder_ref="h2"))
        ),
        refused(
            "a lease bound to another project by its heartbeat",
            "lease_not_found",
            store=Store(bound=(OTHER_PROJECT, JOB, WORKER)),
        ),
        refused(
            "a lease bound to another job",
            "lease_not_found",
            store=Store(bound=(PROJECT, OTHER_PROJECT, WORKER)),
        ),
        refused(
            "a lease the store refuses as another tenant's beat (signed for another organization)",
            "lease_not_found",
            store=Store(refuse="lease_not_found"),
        ),
    ]
    check(
        "every lease that is not this caller's answers exactly alike",
        all(r == not_found[0] for r in not_found)
        and not_found[0]
        == {
            "code": "lease_not_found",
            "status": "BLOCKED",
        },
    )
    # Bound to another project or job: nothing about the lease is told apart from an unknown one,
    # whatever would have refused next (its state, the profile, the publication).
    broken_job, broken_digest = _broken_publication()
    bound_cases: list[tuple[str, tuple[str, str, str], dict[str, Any]]] = []
    for where, other in (
        ("another project", (OTHER_PROJECT, JOB, WORKER)),
        ("another job", (PROJECT, OTHER_PROJECT, WORKER)),
        ("another worker", (PROJECT, JOB, "worker-2")),
    ):
        bound_cases += [
            (f"{where}, cuda with no profile", other, {"device": "cuda"}),
            (
                f"{where}, released",
                other,
                {"store": Store(bound=other, facts=facts(state="released"))},
            ),
            (f"{where}, a broken publication", other, {"job": broken_job, "digest": broken_digest}),
            (f"{where}, plain", other, {}),
        ]
    for label, other, kwargs in bound_cases:
        kwargs.setdefault("store", Store(bound=other))
        target = kwargs.pop("job", job)
        target_digest = kwargs.pop("digest", digest)
        code, answer = run_command(target, target_digest, interpreter=interp, **kwargs)
        check(
            f"a lease bound elsewhere, {label}: exactly lease_not_found (got {code} {answer})",
            code == cli.EXIT_BLOCKED and answer == not_found[0],
        )
        check(f"a lease bound elsewhere, {label}: no beat", kwargs["store"].beats == [])
    quiet = Store(facts=facts(provider="byoc_kubernetes"))
    run_command(job, digest, store=quiet, interpreter=interp)
    check("no beat is sent for a lease that is not this caller's", quiet.beats == [])
    refused("a released lease", "lease_not_active", store=Store(facts=facts(state="released")))
    refused("an expired lease", "lease_expired", store=Store(refuse="lease_expired"))
    refused("a stale fencing epoch", "stale_epoch", store=Store(refuse="stale_epoch"))
    refused("the first beat not confirmed", "heartbeat_unconfirmed", store=Store(refuse="busy"))
    refused("no identity key (unresolved reference)", "key_not_configured", key=None)
    refused("no heartbeat store (no database)", "heartbeat_store_not_configured", store=None)
    # cuda: the worker's stored qualified profile for the leased device, or nothing runs.
    nothing = Profiles()
    refused("cuda with no stored profile", "profile_missing", store=Store(), device="cuda")
    refused(
        "cuda with a profile that does not qualify the leased device",
        "profile_missing",
        store=Store(),
        device="cuda",
        profiles=nothing,
    )
    check(
        "the profile is asked for this worker and the leased device",
        nothing.asked == [(WORKER, "GPU-leased")],
    )
    refused(
        "cuda with no leased device",
        "profile_missing",
        store=Store(),
        device="cuda",
        profiles=Profiles(gpu="gpu"),
        device_uuid=None,
    )
    # `cpu` runs only a job compiled for one: never a GPU job's stand-in.
    for label, change in (
        ("bf16", {"bf16": True}),
        ("fp16", {"fp16": True}),
        ("qlora", {"adapter": "qlora", "load_in_4bit": True}),
        ("4-bit lora", {"load_in_4bit": True}),
    ):
        _c, j, _d = compiled()
        config = j / "axolotl" / "config.yml"
        document = {**json.loads(config.read_text()), **change}
        config.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n")
        manifest = j / "axolotl" / "compiled.json"
        recorded = json.loads(manifest.read_text())
        recorded["config"]["sha256"] = t2.sha(config)
        manifest.write_text(json.dumps(recorded))
        exit_code, result = run_command(j, t2.sha(manifest), store=Store(), interpreter=interp)
        check(
            f"a {label} job with --device cpu: BLOCKED cpu_proof_not_eligible (got {result})",
            exit_code == cli.EXIT_BLOCKED and result.get("code") == "cpu_proof_not_eligible",
        )
        check(f"a {label} job with --device cpu: nothing launched", launches(record) == [])
    check("the compiled fp32 LoRA job is cpu-eligible", tj._cpu_eligible(comp.config))
    # The inputs are checked after the lease: a tampered job never runs, even under a good lease.
    untouched = Store()
    tampered = refused(
        "a wrong inputs digest", "inputs_tampered", store=untouched, inputs_sha256="0" * 64
    )
    check(
        "the refusal says why",
        tampered.get("reason") == "manifest_differs_from_recorded_digest",
    )
    check(
        "refused before the lease is read or beaten: the lease is left exactly as it was",
        untouched.asked == [] and untouched.beats == [] and untouched.bound is None,
    )
    read_only_cases: tuple[tuple[str, dict[str, Any]], ...] = (
        ("an unknown lease", {"facts": wh.HeartbeatRefused("lease_not_found")}),
        ("another holder's lease", {"facts": facts(holder_ref="h2")}),
        ("a released lease", {"facts": facts(state="released")}),
    )
    for label, kwargs in read_only_cases:
        read_only = Store(**kwargs)
        run_command(job, digest, store=read_only, interpreter=interp)
        check(f"{label}: read only, no beat sent", bool(read_only.asked) and read_only.beats == [])
    no_profile = Store()
    run_command(job, digest, store=no_profile, interpreter=interp, device="cuda")
    check("cuda with no profile: no beat sent", no_profile.beats == [])
    for label, argv in (
        ("an organization id that is not a canonical UUID", {"organization_id": ORG.upper()}),
        ("a project id that is not a UUID", {"project_id": "p"}),
        ("a relative job directory", {"job_directory": "relative/job"}),
    ):
        exit_code, _r = run_command(job, digest, store=Store(), interpreter=interp, **argv)
        check(f"{label}: usage error", exit_code == cli.EXIT_USAGE)
        check(f"{label}: nothing launched", launches(record) == [])


# -- running, idempotence, resume, a lost lease ------------------------------------------------


def run_suite() -> None:
    record = t3.scratch("rec")
    _c, job, digest = compiled()
    out = job / "output"
    first = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    slow = t3.trainer(first, out, record)
    store = Store()
    exit_code, result = run_command(job, digest, store=store, interpreter=slow)
    receipt = result.get("receipt", {})
    check(
        f"a cpu run under its lease: COMPLETED (got {result})",
        exit_code == cli.EXIT_SUPPORTED
        and result.get("status") == "COMPLETED"
        and receipt.get("device") == "cpu"
        and receipt.get("global_step") == 8
        and receipt.get("publication_generation") == 1
        and receipt.get("resumed_from_step") is None,
    )
    check(
        "the receipt carries the run's status, config hashes and final loss",
        receipt.get("status") == "completed"
        and receipt.get("config_sha256") == t2.sha(job / "axolotl" / "config.yml")
        and receipt.get("training_config_sha256") == job.name
        and type(receipt.get("final_loss")) is float
        and receipt.get("gpu_indices") == [],
    )
    check(
        "the receipt names the published artifact by its manifest hash",
        receipt.get("artifact_manifest_sha256")
        == sv._publish(job / "output", None).manifest_sha256,
    )
    check(
        "the receipt names the publication by hash (read only after COMPLETED)",
        publication_named(job, result),
    )
    publication = job / "publication.json"
    check("the trainer was launched once", len(launches(record)) == 1)
    check(
        "every supervised child's process group was recorded for this lease, holder and epoch "
        "before it started (FTF-0802-F1)",
        len(store.recorded) >= 3
        and all(
            (lease, holder, epoch) == (uuid.UUID(LEASE), HOLDER, 7)
            and identity.pgid == identity.leader_pid
            for lease, holder, epoch, identity in store.recorded
        ),
    )
    beat = store.beats[0] if store.beats else None
    check(
        "the beats are signed for this organization, project, job, lease, holder, epoch and worker",
        beat is not None
        and (
            str(beat.organization_id),
            str(beat.project_id),
            str(beat.job_id),
            str(beat.lease_id),
            beat.provider,
            beat.holder_ref,
            beat.fencing_epoch,
            beat.worker_id,
            beat.last_state,
        )
        == (ORG, PROJECT, JOB, LEASE, "local_nvidia", HOLDER, 7, WORKER, "starting"),
    )
    check(
        "the first beat is the run's own (`starting`), then `running` while the children run, "
        "then one `finishing` before the adapter package (FTF-0715-P3)",
        all(b.last_state == "running" for b in store.beats[1:-1])
        and store.beats[-1].last_state == "finishing",
    )
    check(
        "each beat has a new sequence number",
        [b.seq for b in store.beats] == sorted({b.seq for b in store.beats}),
    )

    # Idempotent: a complete publication is not run again.
    before = t2.sha(publication)
    exit_code, again = run_command(job, digest, store=store, interpreter=slow)
    check(
        f"a second run on a complete publication: ALREADY_PUBLISHED (got {again})",
        exit_code == cli.EXIT_SUPPORTED
        and again.get("status") == "ALREADY_PUBLISHED"
        and again.get("code") == "publication_complete"
        and again.get("receipt") == {"publication_generation": 1},
    )
    check("...nothing launched", len(launches(record)) == 1)
    check("...the publication is untouched", t2.sha(publication) == before)
    check(
        "...one beat proved the lease is this project's, then one `finishing` before its "
        "adapter package is registered (FTF-0715-P3), and none after them",
        [b.last_state for b in store.beats[-2:]] == ["starting", "finishing"],
    )

    # Killed after checkpoint 4: the later published files are gone; the command resumes.
    shutil.rmtree(out / "checkpoint-8")
    for path in out.iterdir():
        if path.is_file():
            path.unlink()
    full = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    shutil.rmtree(full / "checkpoint-4")
    shutil.copytree(out / "checkpoint-4", full / "checkpoint-4")
    exit_code, resumed = run_command(
        job, digest, store=store, interpreter=t3.trainer(full, out, record)
    )
    receipt = resumed.get("receipt", {})
    check(
        f"the later published files gone: resumed from step 4 (got {resumed})",
        exit_code == cli.EXIT_SUPPORTED
        and resumed.get("status") == "COMPLETED"
        and receipt.get("resumed_from_step") == 4
        and receipt.get("global_step") == 8
        and receipt.get("publication_generation") == 2,
    )
    check(
        "the resume launched the trainer on the resume config",
        launches(record)[-1].split()
        == ["-I", "-m", sv.ENTRY_MODULE, str(job / "axolotl" / "resume-4.yml")],
    )
    exit_code, third = run_command(job, digest, store=store, interpreter=slow)
    check(
        "after the resume the publication is complete again",
        third.get("status") == "ALREADY_PUBLISHED"
        and third.get("receipt") == {"publication_generation": 2},
    )

    # Nothing published left intact: never a silent restart over published work.
    shutil.rmtree(out)
    count = len(launches(record))
    exit_code, gone = run_command(job, digest, store=store, interpreter=slow)
    check(
        f"no published checkpoint intact: BLOCKED resume_incompatible (got {gone})",
        exit_code == cli.EXIT_BLOCKED
        and gone.get("status") == "BLOCKED"
        and gone.get("code") == "resume_incompatible",
    )
    check("...nothing launched", len(launches(record)) == count)

    # A child whose identity cannot be recorded for the lease never starts.
    record = t3.scratch("rec")
    _c, job, digest = compiled()
    refusing = Store(refuse_record="lease_not_active")
    source = t2.synthetic_output(t3.scratch("syn") / "output")
    exit_code, unrecorded = run_command(
        job, digest, store=refusing, interpreter=t3.trainer(source, job / "output", record)
    )
    check(
        f"an unrecordable child: FAILED trainer_identity_unrecorded (got {unrecorded})",
        exit_code == cli.EXIT_BLOCKED
        and unrecorded.get("status") == "FAILED"
        and unrecorded.get("code") == "trainer_identity_unrecorded",
    )
    check(
        "...no trainer launched, nothing published",
        launches(record) == [] and not (job / "publication.json").exists(),
    )

    # A lease lost while the trainer runs: killed, FAILED lease_lost, nothing published.
    record = t3.scratch("rec")
    _c, job, digest = compiled()
    source = t2.synthetic_output(t3.scratch("syn") / "output")
    hang = t3.script(
        f'case "$2" in *preflight_step.py) exec {sys.executable} {t2.PREFLIGHT_STUB} "$3";; esac\n'
        f'if [ "$2" = "-m" ]; then echo "$@" >> {record}/launches; sleep 30; '
        f"cp -r {source}/. {job}/output/; exit 0; fi\nexit 0\n"
    )
    lost = Store(fail_after=2)
    exit_code, failed = run_command(job, digest, store=lost, interpreter=hang)
    check(
        f"a lease lost while training: FAILED lease_lost (got {failed})",
        exit_code == cli.EXIT_BLOCKED
        and failed.get("status") == "FAILED"
        and failed.get("code") == "lease_lost"
        and failed.get("reason") == "the_worker_no_longer_holds_its_lease",
    )
    check("...the trainer had been launched", len(launches(record)) == 1)
    check(
        "...the lease beat (`running`) while the trainer ran",
        [b.last_state for b in lost.beats] == ["starting", "running"],
    )
    check("...nothing published", not (job / "publication.json").exists())


def edges_suite() -> None:
    """Exact comparisons: codes, states, devices and owners are matched as given, never folded."""
    comp, job, digest = compiled()
    record = t3.scratch("rec")
    interp = t3.trainer(t2.synthetic_output(t3.scratch("syn") / "o"), job / "output", record)
    for label, store, code in (
        ("a store refusal keeps its code", Store(facts=wh.HeartbeatRefused("store_unavailable")),
         "store_unavailable"),
        ("a refusal code is matched exactly, never folded",
         Store(facts=wh.HeartbeatRefused(" Lease_Not_Found")), " Lease_Not_Found"),
        ("a state is matched exactly: ACTIVE is not active",
         Store(facts=SimpleNamespace(provider="local_nvidia", resource_id=None, holder_ref=HOLDER,
                                     fencing_epoch=7, state="ACTIVE")), "lease_not_active"),
    ):  # fmt: skip
        code_, result = run_command(job, digest, store=store, interpreter=interp)
        check(f"{label} (got {result})", result.get("code") == code and store.beats == [])
    with unittest.mock.patch.object(
        wh.Heartbeater, "beat", side_effect=wh.LeaseLost(" Worker_Mismatch")
    ):
        code_, result = run_command(job, digest, store=Store(), interpreter=interp)
    check(
        f"a lost-lease code on the first beat is matched exactly (got {result})",
        result.get("code") == " Worker_Mismatch",
    )
    check("...nothing launched", launches(record) == [])

    def direct(**over: Any) -> tj.JobOutcome:
        values: dict[str, Any] = {
            "organization_id": uuid.UUID(ORG),
            "project_id": PROJECT,
            "job_id": JOB,
            "lease_id": LEASE,
            "holder_ref": HOLDER,
            "worker_id": WORKER,
            "job_directory": job,
            "inputs_sha256": digest,
            "device": "cpu",
        }
        values.update(over)
        return tj.run_compiled_job(
            tj.JobRequest(**values),
            server_key=None,
            store=None,
            leased_device_uuid=lambda: None,
            profiles=lambda: None,
            interpreter="/nonexistent",
            packager=RecordingPackager(),
        )

    for device in ("CPU", "cuda ", "tpu", ""):
        check(f"device {device!r}: device_invalid", direct(device=device).code == "device_invalid")
    check("a valid request reaches the lease (no key here)", direct().code == "key_not_configured")
    # A run's own refusal keeps its state exactly: only "blocked" is BLOCKED, anything else FAILED.
    ready = Store()
    for state, status in (("blocked", "BLOCKED"), ("failed", "FAILED"), ("Blocked", "FAILED")):
        error = sv.AxolotlRunError("gpu_unavailable", "stand_in", state=state)
        with unittest.mock.patch.object(tj, "supervise_axolotl_run", side_effect=error):
            outcome = tj.run_compiled_job(
                tj.JobRequest(
                    organization_id=uuid.UUID(ORG), project_id=PROJECT, job_id=JOB,
                    lease_id=LEASE, holder_ref=HOLDER, worker_id=WORKER, job_directory=job,
                    inputs_sha256=digest, device="cpu",
                ),
                server_key=KEY, store=ready, leased_device_uuid=lambda: None,
                profiles=lambda: None, interpreter="/nonexistent",
                packager=RecordingPackager(),
            )  # fmt: skip
        check(
            f"a run refusal of state {state!r} is {status} with its code and reason",
            (outcome.status, outcome.code, outcome.reason)
            == (status, "gpu_unavailable", "stand_in"),
        )
    owned, owned_digest = owned_job(ORG, PROJECT)
    check(
        "a project id differing only in case is another project's",
        direct(job_directory=owned, inputs_sha256=owned_digest, project_id=PROJECT.upper()).code
        == "inputs_not_this_project",
    )
    upper = cc.CompiledJob(
        inputs=comp, max_wall_clock_seconds=60.0, organization_id=None,
        project_id=PROJECT.upper(),
        base_manifest_sha256=cc.load_compiled_inputs(job, digest).base_manifest_sha256,
        template_quantization_fingerprint=cc.load_compiled_inputs(
            job, digest
        ).template_quantization_fingerprint,  # FTF-H014-P2
    )  # fmt: skip
    with unittest.mock.patch.object(tj, "load_compiled_inputs", return_value=upper):
        check(
            "a recorded owner is compared as recorded, not folded",
            direct(project_id=PROJECT.upper()).code == "key_not_configured"
            and direct().code == "inputs_not_this_project",
        )
    # The manifest's training config hash is compared to the directory name exactly.
    manifest = job / "axolotl" / "compiled.json"
    document = json.loads(manifest.read_text())
    document["training_config_sha256"] = job.name.upper()
    shouting = job.parent / job.name.upper()
    shutil.copytree(job, shouting, symlinks=True)
    (shouting / "axolotl" / "compiled.json").write_text(json.dumps(document))
    read = cc.load_compiled_inputs(shouting, t2.sha(shouting / "axolotl" / "compiled.json"))
    check(
        "a directory named exactly as its recorded config hash is accepted as recorded",
        read.inputs.training_config_sha256 == job.name.upper(),
    )


def budget_suite() -> None:
    """The run's wall clock is the budget the compile recorded, on the fresh and the resume path."""
    for path in ("fresh", "resume"):
        _c, job, _d = compiled()
        record = t3.scratch("rec")
        if path == "resume":
            out = job / "output"
            first = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
            t2.supervise(_c, job, t3.trainer(first, out, record))
            shutil.rmtree(out / "checkpoint-8")
            for leftover in out.iterdir():
                if leftover.is_file():
                    leftover.unlink()
        manifest = job / "axolotl" / "compiled.json"
        document = json.loads(manifest.read_text())
        document["max_wall_clock_seconds"] = 3.0
        manifest.write_text(json.dumps(document))
        sleeper = t3.script(
            f'case "$2" in *preflight_step.py) exec {sys.executable} {t2.PREFLIGHT_STUB} "$3";;\n'
            "  *checkpoint_check.py) shift 2; "
            f'exec {sys.executable} {t2.CHECKPOINT_STUB} "$@";; esac\n'
            f'if [ "$2" = "-m" ]; then sleep 60; fi\nexit 0\n'
        )
        started = time.monotonic()
        code, result = run_command(job, t2.sha(manifest), store=Store(), interpreter=sleeper)
        took = time.monotonic() - started
        check(
            f"{path}: a 3-second compiled budget stops the trainer, time_limit_exceeded "
            f"(got {result})",
            code == cli.EXIT_BLOCKED
            and result.get("status") == "FAILED"
            and result.get("code") == "time_limit_exceeded",
        )
        check(f"{path}: at the compiled budget ({took:.1f}s), not a default", took < 30)


def published_suite() -> None:
    """`published_state` never calls work done that is not intact, nor another config's."""
    _c, job, _d = compiled()
    out = job / "output"
    t2.supervise(
        _c, job, t3.trainer(t2.synthetic_output(t3.scratch("syn") / "o"), out, t3.scratch("r"))
    )
    sha = _c.training_config_sha256
    check("nothing published: None", sv.published_state(t3.scratch("empty"), sha) is None)
    complete = sv.published_state(job, sha)
    check(
        "intact: complete, generation 1",
        complete is not None and complete.complete and complete.generation == 1,
    )
    expect(
        "a publication of another training config",
        lambda: sv.published_state(job, "f" * 64),
        "resume_incompatible",
        "checkpoint_from_another_training_config",
    )
    late = out / "checkpoint-8" / "trainer_state.json"
    saved = late.read_bytes()
    late.write_bytes(saved + b" ")
    state = sv.published_state(job, sha)
    check(
        "the last checkpoint changed: not complete, resume from the intact step 4",
        state is not None
        and not state.complete
        and state.resume_step == 4
        and state.generation == 1,
    )
    late.write_bytes(saved)
    early = out / "checkpoint-4" / "trainer_state.json"
    kept = early.read_bytes()
    early.write_bytes(kept + b" ")
    expect(
        "only the last checkpoint intact: nothing below it to resume from",
        lambda: sv.published_state(job, sha),
        "resume_incompatible",
        "no_intact_published_checkpoint_to_resume_from",
    )
    early.write_bytes(kept)
    artifact = out / "adapter_model.safetensors"
    artifact_bytes = artifact.read_bytes()
    artifact.write_bytes(artifact_bytes + b" ")
    state = sv.published_state(job, sha)
    check(
        "the artifact changed, every checkpoint intact: resume from step 4, not complete",
        state is not None and not state.complete and state.resume_step == 4,
    )
    artifact.write_bytes(artifact_bytes)
    # A checkpoint replaced by a symlink to identical bytes is not the published directory.
    real = out / "checkpoint-4"
    copy_of = t3.scratch("cp") / "checkpoint-4"
    shutil.copytree(real, copy_of)
    moved = out.parent / "checkpoint-4.orig"
    real.rename(moved)
    real.symlink_to(copy_of)
    expect(
        "a checkpoint that is a symlink is not intact",
        lambda: sv.published_state(job, sha),
        "resume_incompatible",
        "no_intact_published_checkpoint_to_resume_from",
    )
    real.unlink()
    moved.rename(real)
    publication = job / "publication.json"
    original = publication.read_text()
    for label, text, reason in (
        ("an unreadable publication", "not json", "publication_unreadable"),
        ("a publication without its generation", json.dumps({"checkpoints": []}),
         "publication_unreadable"),
        ("a publication with no checkpoint", json.dumps({**json.loads(original),
         "checkpoints": []}), "no_published_checkpoint"),
    ):  # fmt: skip
        publication.write_text(text)
        expect(label, lambda: sv.published_state(job, sha), "resume_incompatible", reason)
    publication.write_text(original)
    # Through the command: a publication of another config in the job is never "done".
    publication = job / "publication.json"
    document = json.loads(publication.read_text())
    document["training_config_sha256"] = "f" * 64
    publication.write_text(json.dumps(document))
    code, result = run_command(job, _d, store=Store(), interpreter="/nonexistent")
    check(
        f"another config's publication through the command: resume_incompatible (got {result})",
        code == cli.EXIT_BLOCKED and result.get("code") == "resume_incompatible",
    )


FACTORY: Any = "FACTORY"


class _Rows:
    def __init__(self, value: Any) -> None:
        self.value = value

    def first(self) -> Any:
        return self.value

    def scalars(self) -> _Rows:
        return self


def store_suite() -> None:
    """The read-only binding read and the profile reader, over a recording session (the live
    database half is tests/integration/test_ftf_r003_p4_lease.py)."""
    from sqlalchemy.dialects import postgresql
    from workers.training import heartbeat_binding as binding_module

    from app.compute import lease_heartbeat_store as store_module

    # Typed loosely on purpose: these suites swap module functions for recorders.
    store: Any = store_module
    binding_mod: Any = binding_module

    org, lease = uuid.UUID(ORG), uuid.UUID(LEASE)
    calls: list[tuple[Any, str, dict[str, Any]]] = []
    answer: list[Any] = [None]

    def execute(session: Any, organization: Any, statement: Any) -> _Rows:
        compiled = statement.compile(dialect=postgresql.dialect())
        calls.append((organization, str(compiled), dict(compiled.params)))
        return _Rows(answer[0])

    saved = store.execute_tenant_scoped
    store.execute_tenant_scoped = execute
    try:
        ctx = SimpleNamespace(organization_id=org)
        answer[0] = (uuid.UUID(PROJECT), uuid.UUID(JOB), WORKER)
        got = store.lease_binding(None, ctx, lease)
        check(
            "lease_binding: the stored project, job and worker, as strings",
            got == (PROJECT, JOB, WORKER),
        )
        organization, sql, params = calls[-1]
        check(
            "lease_binding: one read of this organization's heartbeat row of this lease",
            organization == org
            and sql.startswith(
                "SELECT compute_lease_heartbeats.project_id, compute_lease_heartbeats.job_id, "
                "compute_lease_heartbeats.worker_id \nFROM compute_lease_heartbeats"
            )
            and sql.endswith(
                "WHERE compute_lease_heartbeats.organization_id = %(organization_id_1)s::UUID "
                "AND compute_lease_heartbeats.lease_id = %(lease_id_1)s::UUID"
            )
            and params == {"organization_id_1": org, "lease_id_1": lease}
            and "FOR UPDATE" not in sql,
        )
        count = len(calls)
        check(
            "lease_binding: a text id reads nothing and is None",
            store.lease_binding(None, ctx, LEASE) is None and len(calls) == count,
        )
        answer[0] = None
        check("lease_binding: never beaten is None", store.lease_binding(None, ctx, lease) is None)
        answer[0] = (None, None, None)
        check(
            "lease_binding: an unbeaten-lease claim row (no job) is None",
            store.lease_binding(None, ctx, lease) is None,
        )
        answer[0] = (uuid.UUID(PROJECT), None, None)
        check(
            "lease_binding: a row without a job is None",
            store.lease_binding(None, ctx, lease) is None,
        )
    finally:
        store.execute_tenant_scoped = saved

    # SqlHeartbeatStore.binding: one tenant-scoped session, the store's own organization.
    sessions: list[Any] = []

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        sessions.append((factory, context))
        yield "SESSION"

    seen: list[Any] = []

    def _seen_binding(s: Any, c: Any, i: Any) -> tuple[str, str, str]:
        seen.append((s, c, i))
        return ("p", "j", "w")

    saved_scoped, saved_binding = binding_mod.tenant_scoped_session_for, binding_mod.lease_binding
    try:
        binding_mod.tenant_scoped_session_for = scoped
        binding_mod.lease_binding = _seen_binding
        bs = binding_mod.SqlHeartbeatStore(
            FACTORY, org, settings=store.HeartbeatSettings(10, 30), server_key=KEY,
            request_id="req-p4",
        )  # fmt: skip
        got = bs.binding(lease)
        check(
            "SqlHeartbeatStore.binding reads through one tenant-scoped session",
            got == ("p", "j", "w")
            and seen == [("SESSION", bs._context, lease)]
            and sessions == [("FACTORY", bs._context)]
            and bs._context.organization_id == org,
        )
        binding_mod.lease_binding = lambda s, c, i: None
        check("SqlHeartbeatStore.binding: never beaten is None", bs.binding(lease) is None)

        def refused(s: Any, c: Any, i: Any) -> Any:
            raise store.LeaseHeartbeatError("lease_not_found")

        binding_mod.lease_binding = refused
        try:
            bs.binding(lease)
            code = None
        except wh.HeartbeatRefused as exc:
            code = exc.code
        check(
            "SqlHeartbeatStore.binding: a store refusal keeps its code", code == "lease_not_found"
        )
    finally:
        binding_mod.tenant_scoped_session_for = saved_scoped
        binding_mod.lease_binding = saved_binding
    profiles_suite()


def _profile_row(**over: Any) -> Any:
    from workers.training.nvidia_environment_validation import GpuDevice, SupportedNvidiaProfile

    gpus = tuple(
        GpuDevice(
            index=n, name=f"GPU {n}", uuid=f"GPU-{n}", driver_version="550.54.15",
            memory_total_bytes=(80 + n) << 30, memory_free_bytes=79 << 30,
            compute_capability=(8, 0),
        )
        for n in (0, 1)
    )  # fmt: skip
    profile = SupportedNvidiaProfile(
        status="SUPPORTED", host_profile="linux", in_container=True, driver_version="550.54.15",
        cuda_version="12.4", torch_version="2.4.0", gpus=gpus, qualified_device_indices=(1,),
        bf16_supported=True, storage_path="/srv", storage_free_bytes=1 << 40,
        object_store_bucket="b", probes=(),
    )  # fmt: skip
    values: dict[str, Any] = {
        "status": "SUPPORTED",
        "profile_json": json.loads(json.dumps(profile.to_dict())),
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(over)
    return SimpleNamespace(**values)


NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _blocked_profile() -> Any:
    from workers.training.nvidia_environment_validation import BlockedEnvironment, ProbeOutcome

    return BlockedEnvironment(
        status="BLOCKED",
        failed_probe="nvidia_smi",
        code="nvidia_smi_missing",
        detail="nvidia-smi is not installed",
        failed_probes=("nvidia_smi",),
        probes=(ProbeOutcome(probe="nvidia_smi", status="failed", code="nvidia_smi_missing"),),
    )


def profiles_suite() -> None:
    from sqlalchemy.dialects import postgresql

    import app.auth.tenant_isolation_query_guards as guards_module
    import app.db.tenant_context as tenant_context_module

    guards: Any = guards_module
    tenant_context: Any = tenant_context_module

    org = uuid.UUID(ORG)
    calls: list[tuple[Any, str, dict[str, Any]]] = []
    answer: list[Any] = [None]
    sessions: list[Any] = []

    def execute(session: Any, organization: Any, statement: Any) -> _Rows:
        compiled = statement.compile(dialect=postgresql.dialect())
        calls.append((organization, str(compiled), dict(compiled.params)))
        return _Rows(answer[0])

    @contextlib.contextmanager
    def scoped(factory: Any, context: Any) -> Any:
        sessions.append((factory, context.organization_id))
        yield "SESSION"

    saved = (guards.execute_tenant_scoped, tenant_context.tenant_scoped_session_for)
    guards.execute_tenant_scoped = execute
    tenant_context.tenant_scoped_session_for = scoped
    try:
        reader = tj.SqlHardwareProfiles(FACTORY, org, now=lambda: NOW)
        answer[0] = _profile_row()
        gpu = reader.leased_profile("Worker-1 ", "GPU-1")
        check(
            "the latest unexpired SUPPORTED profile, narrowed to the leased device it qualifies",
            gpu is not None
            and [(g.index, g.uuid, g.memory_total_bytes) for g in gpu.gpus]
            == [(1, "GPU-1", 81 << 30)]
            and gpu.qualified_device_indices == (1,)
            and gpu.bf16_supported is True
            and gpu.driver_version == "550.54.15",
        )
        organization, sql, params = calls[-1]
        check(
            "one read: this organization's and this worker's latest profile row",
            organization == org
            and sessions[-1] == (FACTORY, org)
            and "FROM worker_hardware_profiles" in sql
            and "WHERE worker_hardware_profiles.organization_id = %(organization_id_1)s::UUID "
            "AND worker_hardware_profiles.worker_id = %(worker_id_1)s"
            in sql
            and sql.endswith(
                "ORDER BY worker_hardware_profiles.recorded_at DESC, "
                "worker_hardware_profiles.id DESC \n LIMIT %(param_1)s"
            )
            and params == {"organization_id_1": org, "worker_id_1": "Worker-1 ", "param_1": 1}
            and "status" not in sql.split("WHERE")[1],
        )
        for label, row, device in (
            ("a device it does not qualify", _profile_row(), "GPU-0"),
            ("a device it does not list", _profile_row(), "GPU-9"),
            ("no profile", None, "GPU-1"),
            ("expired at this instant", _profile_row(expires_at=NOW), "GPU-1"),
            ("a BLOCKED row", _profile_row(status="BLOCKED"), "GPU-1"),
            ("an unreadable profile", _profile_row(profile_json={"status": "SUPPORTED"}), "GPU-1"),
            (
                "a blocked profile under a SUPPORTED status",
                _profile_row(profile_json=json.loads(json.dumps(_blocked_profile().to_dict()))),
                "GPU-1",
            ),
        ):
            answer[0] = row
            check(
                f"profile reader: {label} gives nothing",
                reader.leased_profile(WORKER, device) is None,
            )
        answer[0] = _profile_row(expires_at=(NOW + timedelta(seconds=1)).replace(tzinfo=None))
        check(
            "profile reader: a naive expiry is read as UTC",
            reader.leased_profile(WORKER, "GPU-1") is not None,
        )
        answer[0] = _profile_row(expires_at=NOW.replace(tzinfo=None))
        check("profile reader: a naive expiry at this instant is expired",
              reader.leased_profile(WORKER, "GPU-1") is None)  # fmt: skip
        default = tj.SqlHardwareProfiles(FACTORY, org)
        answer[0] = _profile_row(expires_at=datetime.now(UTC) + timedelta(hours=1))
        check(
            "profile reader: the default clock is now",
            default.leased_profile(WORKER, "GPU-1") is not None,
        )
        answer[0] = _profile_row(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        check(
            "profile reader: the default clock sees an expired row",
            default.leased_profile(WORKER, "GPU-1") is None,
        )
    finally:
        guards.execute_tenant_scoped, tenant_context.tenant_scoped_session_for = saved


def owned_job(organization_id: str | None, project_id: str | None) -> tuple[Path, str]:
    from workers.training.training_job_preparation import prepare_training_job

    case = t2.fix.build()
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    comp = cc.compile_axolotl_inputs(
        case.config,
        job_directory=prepared.job_directory,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits(),
        organization_id=organization_id,
        project_id=project_id,
        tokenizer_revision=case.config.doc["tokenizer"]["revision"],  # FTF-H014-P2
    )
    return prepared.job_directory, cc.inputs_sha256(comp)


def gated_job(
    method: str, dtype: str, *, gate: bool = True, edit: Any = None
) -> tuple[Path, str, Any]:
    """A job compiled from a prepared base, its launch gate recorded (FTF-R003-P4-F1) or not."""
    from workers.training.qlora_eligibility import gate_inputs_of
    from workers.training.training_job_preparation import prepare_training_job

    case = t2.fix.build(method=method, dtype=dtype, edit=edit)
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    comp = cc.compile_axolotl_inputs(
        case.config,
        job_directory=prepared.job_directory,
        base_directory=prepared.base.directory,
        renderer=prepared.chat_renderer,
        splits=case.splits(),
        launch_gate=gate_inputs_of(case.config.doc, prepared.base) if gate else None,
        tokenizer_revision=case.config.doc["tokenizer"]["revision"],  # FTF-H014-P2
    )
    return prepared.job_directory, cc.inputs_sha256(comp), comp


def gpu_profile(*devices: tuple[int, int, int], bf16: bool = True, leased: int = 0) -> Any:
    """A stored SUPPORTED profile narrowed to the leased device, as `SqlHardwareProfiles`
    returns it: (index, compute capability major*10+minor, total GiB) per qualified GPU."""
    from workers.training.nvidia_environment_validation import GpuDevice, SupportedNvidiaProfile

    gpus = tuple(
        GpuDevice(
            index=index, name=f"SIMULATED GPU {index}", uuid=f"GPU-{index}",
            driver_version="550.54.15", memory_total_bytes=gib << 30,
            memory_free_bytes=gib << 30, compute_capability=(cc_ // 10, cc_ % 10),
        )
        for index, cc_, gib in devices
    )  # fmt: skip
    full = SupportedNvidiaProfile(
        status="SUPPORTED", host_profile="linux", in_container=True, driver_version="550.54.15",
        cuda_version="12.4", torch_version="2.4.0", gpus=gpus,
        qualified_device_indices=tuple(g.index for g in gpus), bf16_supported=bf16,
        storage_path="/srv", storage_free_bytes=1 << 40, object_store_bucket="b", probes=(),
    )  # fmt: skip
    import dataclasses as dc

    chosen = next(g for g in gpus if g.index == leased)
    return dc.replace(full, gpus=(chosen,), qualified_device_indices=(chosen.index,))


def base_suite() -> None:
    """FTF-R003-P4-F1 (Law 15): the base the job was compiled against is bound under the inputs
    digest; a base changed after the compile is never trained on or published."""

    def base_of(job: Path) -> Path:
        return Path(json.loads((job / "axolotl" / "config.yml").read_text())["base_model"])

    comp, job, digest = compiled()
    recorded = cc.load_compiled_inputs(job, digest).base_manifest_sha256
    check(
        "the compile records the base manifest (FTF-0708-P1's own) under the inputs digest",
        recorded == sv.base_manifest_sha256(base_of(job))
        and json.loads((job / "axolotl" / "compiled.json").read_text())["base_manifest_sha256"]
        == recorded,
    )

    def changed(label: str, edit: Callable[[Path], object]) -> None:
        _c, j, d = compiled()
        record = t3.scratch("rec")
        source = t2.synthetic_output(t3.scratch("syn") / "output")
        interp = t3.trainer(source, j / "output", record)
        edit(base_of(j))
        store = Store()
        exit_code, result = run_command(j, d, store=store, interpreter=interp)
        check(
            f"a base {label} after the compile: BLOCKED base_modified (got {result})",
            exit_code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and result.get("code") == "base_modified",
        )
        check(
            f"a base {label}: no child, no beat, nothing published",
            launches(record) == []
            and store.beats == []
            and store.asked == []
            and not (j / "publication.json").exists(),
        )

    def first_file(base: Path) -> Path:
        return sorted(p for p in base.rglob("*") if p.is_file())[0]

    changed("file changed", lambda b: first_file(b).write_bytes(first_file(b).read_bytes() + b" "))
    changed("file added", lambda b: (b / "extra.bin").write_bytes(b"x"))
    changed("file removed", lambda b: first_file(b).unlink())

    def symlinked(base: Path) -> None:
        target = first_file(base)
        kept = Path(tempfile.mkdtemp()) / "kept"
        kept.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(kept)

    changed("file replaced by a symlink to the same bytes", symlinked)

    # FTF-R003-P4-F2: the window after the run's own check. The base changes during the first
    # beat (after the lease reads); the supervisor, handed the compiled manifest by the live
    # path, refuses before any child, on the fresh run and on the resume.
    class BaseChangedAtFirstBeat(Store):
        def __init__(self, base: Path) -> None:
            super().__init__()
            self.base = base

        def beat(self, token: str) -> Any:
            if not self.beats:
                first_file(self.base).write_bytes(b"changed during the first beat")
            return super().beat(token)

    for path in ("fresh run", "resume"):
        c, j, d = compiled()
        record = t3.scratch("rec")
        out = j / "output"
        source = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
        if path == "resume":
            t2.supervise(c, j, t3.trainer(source, out, t3.scratch("r")))
            shutil.rmtree(out / "checkpoint-8")
            for leftover in out.iterdir():
                if leftover.is_file():
                    leftover.unlink()
        publication = j / "publication.json"
        before = t2.sha(publication) if publication.exists() else None
        configs = sorted(x.name for x in (j / "axolotl").iterdir())
        late = BaseChangedAtFirstBeat(base_of(j))
        exit_code, result = run_command(
            j, d, store=late, interpreter=t3.trainer(source, out, record)
        )
        check(
            f"{path}: the base changed during the first beat: base_modified (got {result})",
            exit_code != cli.EXIT_SUPPORTED
            and result.get("status") in ("BLOCKED", "FAILED")
            and result.get("code") == "base_modified",
        )
        check(
            f"{path}: ...after the first beat, no child, nothing published or written",
            len(late.beats) >= 1
            and launches(record) == []
            and (t2.sha(publication) if publication.exists() else None) == before
            and sorted(x.name for x in (j / "axolotl").iterdir()) == configs,
        )

    # The recorded value edited: the manifest digest refuses it.
    _c, j, d = compiled()
    manifest = j / "axolotl" / "compiled.json"
    document = json.loads(manifest.read_text())
    document["base_manifest_sha256"] = "0" * 64
    manifest.write_text(json.dumps(document))
    code_, result = run_command(j, d, store=Store(), interpreter="/nonexistent")
    check(
        f"the recorded base manifest edited: inputs_tampered (got {result})",
        result.get("code") == "inputs_tampered",
    )
    # Without the recorded value (an older manifest): never run on trust.
    _c, j, _d = compiled()
    manifest = j / "axolotl" / "compiled.json"
    document = json.loads(manifest.read_text())
    del document["base_manifest_sha256"]
    manifest.write_text(json.dumps(document))
    store = Store()
    code_, result = run_command(j, t2.sha(manifest), store=store, interpreter="/nonexistent")
    check(
        f"a compiled job without its base manifest: base_manifest_missing (got {result})",
        result.get("code") == "base_manifest_missing" and store.asked == [],
    )
    check(
        "...the loader reads it as absent, never as something else",
        cc.load_compiled_inputs(j, t2.sha(manifest)).base_manifest_sha256 is None,
    )
    for label, value in (("not hex", "z" * 64), ("short", "0" * 63), ("upper case", "A" * 64),
                         ("not a string", 7)):  # fmt: skip
        _c, j, _d = compiled()
        manifest = j / "axolotl" / "compiled.json"
        document = json.loads(manifest.read_text())
        document["base_manifest_sha256"] = value
        manifest.write_text(json.dumps(document))
        expect(
            f"a recorded base manifest that is {label}",
            functools.partial(cc.load_compiled_inputs, j, t2.sha(manifest)),
            "inputs_tampered",
            "manifest_unreadable",
        )

    # The supervisor holds the launch to it too (the window between the run's check and launch),
    # on the fresh and the resume path, before any child and before a resume config is written.
    comp, job, digest = compiled()
    record = t3.scratch("rec")
    spy = t3.script(f'echo "$@" >> {record}/launches\nexit 1\n')
    expect(
        "the supervisor, handed another base manifest",
        lambda: sv.supervise_axolotl_run(
            comp, job_directory=job, device="cpu", wall_clock_seconds=60, interpreter=spy,
            compiled_base_sha256="0" * 64,
        ),
        "base_modified",
        "base_differs_from_the_compiled_base",
    )  # fmt: skip
    check("...before any child", launches(record) == [])
    out = job / "output"
    first = t2.synthetic_output(t3.scratch("syn") / "output", steps=(4, 8))
    t2.supervise(comp, job, t3.trainer(first, out, t3.scratch("r")))
    configs = sorted(p.name for p in (job / "axolotl").iterdir())
    expect(
        "a resume onto another base",
        lambda: sv.resume_axolotl_run(
            comp, job_directory=job, step=4, device="cpu", wall_clock_seconds=60,
            interpreter=spy, compiled_base_sha256="0" * 64,
        ),
        "base_modified",
    )  # fmt: skip
    check(
        "...no resume config written, no child",
        sorted(p.name for p in (job / "axolotl").iterdir()) == configs and launches(record) == [],
    )
    check(
        "the compile refuses a base that is not plain files",
        _compile_refusal_on_symlinked_base() == "base_modified",
    )


def _compile_refusal_on_symlinked_base() -> str | None:
    from workers.training.training_job_preparation import prepare_training_job

    case = t2.fix.build()
    prepared = prepare_training_job(
        case.config,
        case.artifact,
        connection=t2.fix.fx.CONNECTION,
        workspace_root=case.root,
        mount_datasets=t2.fix.mount,
        training_conversations=lambda _m: case.train,
        fetch=case.store.fetch,
    )
    target = sorted(p for p in prepared.base.directory.rglob("*") if p.is_file())[0]
    kept = Path(tempfile.mkdtemp()) / "kept"
    kept.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(kept)
    try:
        cc.compile_axolotl_inputs(
            case.config,
            job_directory=prepared.job_directory,
            base_directory=prepared.base.directory,
            renderer=prepared.chat_renderer,
            splits=case.splits(),
        )
    except Exception as exc:  # noqa: BLE001
        return str(getattr(exc, "code", type(exc).__name__))
    return None


def gate_suite() -> None:
    """FTF-R003-P4-F1: on `--device cuda` the job is judged on the leased GPU by FTF-0709's gate,
    on the inputs the compile recorded, before any beat or child; nothing runs on trust."""
    from workers.training import qlora_eligibility as qe

    def refused_on(label: str, code: str, job: Path, digest: str, profile: Any) -> None:
        record = t3.scratch("rec")
        spy = t3.script(f'echo "$@" >> {record}/launches\nexit 1\n')
        store = Store()
        exit_code, result = run_command(
            job, digest, store=store, interpreter=spy, device="cuda", profiles=Profiles(profile)
        )
        check(
            f"{label}: BLOCKED {code} (got {result})",
            exit_code == cli.EXIT_BLOCKED
            and result.get("status") == "BLOCKED"
            and result.get("code") == code,
        )
        check(
            f"{label}: no child started, no beat sent",
            launches(record) == [] and store.beats == [] and store.bound is None,
        )

    # The certifier's probe: a real QLoRA fp16 compile on an 8 GiB SM 6.1 card.
    qlora16, qlora16_digest, _c = gated_job("qlora", "fp16")
    refused_on(
        "the certifier's probe: QLoRA fp16 on an 8 GiB SM 6.1 GPU",
        "qlora_device_unsupported",
        qlora16,
        qlora16_digest,
        gpu_profile((0, 61, 8)),
    )
    refused_on(
        "QLoRA on SM 7.0", "qlora_device_unsupported", qlora16, qlora16_digest,
        gpu_profile((0, 70, 80)),
    )  # fmt: skip
    refused_on(
        "QLoRA whose peak bytes exceed the leased GPU",
        "qlora_memory_overrun",
        qlora16,
        qlora16_digest,
        gpu_profile((0, 80, 0)),
    )
    qlora_bf16, qlora_bf16_digest, _c = gated_job("qlora", "bf16")
    refused_on(
        "QLoRA bf16 where bf16 is not proven on the leased GPU",
        "bf16_not_proven",
        qlora_bf16,
        qlora_bf16_digest,
        gpu_profile((0, 80, 80), bf16=False),
    )
    lora_bf16, lora_bf16_digest, _c = gated_job("lora", "bf16")
    refused_on(
        "LoRA bf16 where bf16 is not proven on the leased GPU",
        "bf16_not_proven",
        lora_bf16,
        lora_bf16_digest,
        gpu_profile((0, 80, 80), bf16=False),
    )
    # Missing gate inputs: never run on trust.
    for method, dtype in (("qlora", "fp16"), ("qlora", "bf16"), ("lora", "bf16")):
        job, digest, _c = gated_job(method, dtype, gate=False)
        refused_on(
            f"a {method}/{dtype} job compiled without its launch gate",
            "launch_gate_missing",
            job,
            digest,
            gpu_profile((0, 80, 80)),
        )
    # Recorded gate inputs edited after the compile: the manifest digest refuses them.
    tampered, _d, _c = gated_job("qlora", "fp16")
    manifest = tampered / "axolotl" / "compiled.json"
    document = json.loads(manifest.read_text())
    document["launch_gate"]["model_facts"]["parameter_count"] = 1
    manifest.write_text(json.dumps(document))
    refused_on(
        "launch gate inputs edited after the compile",
        "inputs_tampered",
        tampered,
        _d,
        gpu_profile((0, 80, 80)),
    )
    # Eligible on the leased GPU: the supervisor is reached (its first child, the device probe,
    # is launched; the real GPU run is the owed row).
    for label, job, digest, profile in (
        ("QLoRA fp16 on a qualifying leased GPU", qlora16, qlora16_digest,
         gpu_profile((0, 61, 8), (1, 80, 80), leased=1)),
        ("LoRA bf16 with bf16 proven", lora_bf16, lora_bf16_digest, gpu_profile((0, 80, 80))),
    ):  # fmt: skip
        record = t3.scratch("rec")
        spy = t3.script(f'echo "$@" >> {record}/launches\nexit 1\n')
        store = Store()
        run_command(job, digest, store=store, interpreter=spy, device="cuda",
                    profiles=Profiles(profile))  # fmt: skip
        check(
            f"{label}: the supervisor starts its first child on the leased GPU",
            any("device_probe.py" in line for line in launches(record))
            and [b.last_state for b in store.beats][:1] == ["starting"],
        )
    # The gate itself, on recorded inputs.
    gate = json.loads((qlora16 / "axolotl" / "compiled.json").read_text())["launch_gate"]
    config = json.loads((qlora16 / "axolotl" / "config.yml").read_text())
    check(
        "the compile records the gate's inputs for a 4-bit job, none for an fp32 LoRA job",
        gate["format"] == qe.LAUNCH_GATE_FORMAT
        and gate["doc"]["method"] == "qlora"
        and gate["model_facts"]["parameter_count"] > 0
        and gate["target_tensors"]
        and cc.load_compiled_inputs(qlora16, qlora16_digest).launch_gate == gate
        and cc.load_compiled_inputs(*compiled()[1:]).launch_gate is None,
    )
    eligible = qe.judge_launch_gate(gate, config, gpu_profile((0, 80, 80)))
    check(
        "an eligible 4-bit job: judged on the leased device",
        eligible is not None and eligible.device_index == 0 and eligible.required_bytes > 0,
    )
    two = gpu_profile((0, 80, 80), (1, 80, 80))
    import dataclasses as dc

    both = dc.replace(two, gpus=(*two.gpus, *gpu_profile((1, 80, 80), leased=1).gpus),
                      qualified_device_indices=(0, 1))  # fmt: skip
    for label, args, code in (
        ("more than one device", (gate, config, both), "qlora_memory_unverified"),
        ("no profile", (gate, config, None), "qlora_device_unsupported"),
        ("no recorded facts", ({**gate, "model_facts": None, "model_facts_error": "x"}, config,
                               gpu_profile((0, 80, 80))), "qlora_model_unsupported"),
        ("a quantized target weight", ({**gate, "target_tensors": [[n, "I8", s]
                                        for n, _d, s in gate["target_tensors"]]}, config,
                                       gpu_profile((0, 80, 80))), "qlora_model_unsupported"),
        ("an unreadable gate", ({**gate, "target_tensors": "x"}, config,
                                gpu_profile((0, 80, 80))), "launch_gate_missing"),
        ("another gate format", ({**gate, "format": 2}, config, gpu_profile((0, 80, 80))),
         "launch_gate_missing"),
        ("4-bit asked by load_in_4bit alone", (None, {"load_in_4bit": True},
                                               gpu_profile((0, 80, 80))), "launch_gate_missing"),
    ):  # fmt: skip
        check(
            f"the gate refuses {label}: {code}",
            code_of_gate(functools.partial(qe.judge_launch_gate, *args)) == code,
        )
    check(
        "an fp32 / fp16 LoRA job needs no gate",
        qe.judge_launch_gate(None, {"adapter": "lora", "bf16": False, "fp16": True}, None) is None,
    )
    check(
        "...and the compile records none for it (fp32 and fp16 LoRA)",
        all(
            qe.gate_inputs_of({"method": "lora", "precision": {"compute_dtype": dtype}}, None)  # type: ignore[arg-type]
            is None
            for dtype in ("fp32", "fp16")
        ),
    )


def code_of_gate(action: Callable[[], object]) -> str | None:
    try:
        action()
    except Exception as exc:  # noqa: BLE001
        return str(getattr(exc, "code", type(exc).__name__))
    return None


def owner_suite() -> None:
    """The inputs are bound to whom they were compiled for, when the compile knew it."""
    job, digest = owned_job(ORG, PROJECT)
    read = cc.load_compiled_inputs(job, digest)
    check(
        "the compile records the organization and project it was told",
        (read.organization_id, read.project_id) == (ORG, PROJECT),
    )
    record = t3.scratch("rec")
    source = t2.synthetic_output(t3.scratch("syn") / "output")
    interp = t3.trainer(source, job / "output", record)
    for label, over in (
        ("another project", {"project_id": OTHER_PROJECT}),
        ("another organization", {"organization_id": OTHER_PROJECT}),
    ):
        untouched = Store()
        exit_code, result = run_command(job, digest, store=untouched, interpreter=interp, **over)
        check(
            f"inputs compiled for this project, run claimed for {label}: BLOCKED "
            f"inputs_not_this_project (got {result})",
            exit_code == cli.EXIT_BLOCKED and result.get("code") == "inputs_not_this_project",
        )
        check(
            f"{label}: nothing launched, the lease neither read nor beaten",
            launches(record) == [] and untouched.asked == [] and untouched.beats == [],
        )
    exit_code, result = run_command(job, digest, store=Store(), interpreter=interp)
    check(
        f"inputs compiled for this project, run for it: COMPLETED (got {result})",
        exit_code == cli.EXIT_SUPPORTED and result.get("status") == "COMPLETED",
    )
    only_project, digest2 = owned_job(None, PROJECT)
    exit_code, result = run_command(only_project, digest2, store=Store(), project_id=OTHER_PROJECT)
    check(
        "a project recorded alone still binds",
        result.get("code") == "inputs_not_this_project",
    )
    for label, value in (("upper case", ORG.upper()), ("not a UUID", "org")):
        expect(
            f"a compile told an owner id that is {label}",
            lambda v=value: owned_job(v, PROJECT),  # type: ignore[misc]
            "config_value_invalid",
            "owner_id_is_not_a_canonical_uuid",
        )


def wiring_suite() -> None:
    check(
        "the command's production hooks are the real ones",
        cli.HARDWARE_PROFILES is cli._sql_hardware_profiles
        and cli.HEARTBEAT_STORE is cli._sql_heartbeat_store
        and cli.BYOC_IDENTITY_KEY is cli._resolve_identity_key
        and cli.TRAINING_INTERPRETER() == sys.executable,
    )
    check(
        "without a database there is no hardware profile reader",
        cli._sql_hardware_profiles({}, uuid.UUID(ORG)) is None,
    )
    reader = cli._sql_hardware_profiles(
        {"SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app@127.0.0.1:9/none"}, uuid.UUID(ORG)
    )
    check(
        "with a database the reader is the stored-profile reader of this organization",
        isinstance(reader, tj.SqlHardwareProfiles) and reader._org == uuid.UUID(ORG),
    )
    check(
        "the run handler is registered",
        cli._parser()
        .parse_args(
            [
                "training-job",
                "run",
                *sum(
                    (
                        [f, "x"]
                        for f in (
                            "--job-directory",
                            "--inputs-sha256",
                            "--organization-id",
                            "--project-id",
                            "--job-id",
                            "--lease-id",
                            "--holder-ref",
                            "--worker-id",
                        )
                    ),
                    [],
                ),
                "--device",
                "cpu",
            ]
        )
        .handler
        is cli._training_job_run,
    )
    check(
        "JobOutcome ok only for COMPLETED and ALREADY_PUBLISHED",
        [
            tj.JobOutcome(status=s).ok
            for s in ("COMPLETED", "ALREADY_PUBLISHED", "BLOCKED", "FAILED")
        ]
        == [True, True, False, False],
    )


def main() -> None:
    logging.disable(logging.CRITICAL)
    # Cheapest first: under the mutation gate the first failed check ends the run.
    store_suite()
    publication_named_suite()
    wiring_suite()
    edges_suite()
    lease_suite()
    published_suite()
    owner_suite()
    gate_suite()
    base_suite()
    inputs_suite()  # ten seconds of real compiles: after every suite that needs none
    budget_suite()
    run_suite()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID} training-job run: all checks passed")


if __name__ == "__main__":
    main()
