#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0703-P2 negative-test proof: the measured preflight calibration and its use in the training
estimate. No database or network. Real-GPU clauses are proven on a SIMULATED GPU (scripted FTF-0705
probe results and scripted preflight reports), per CLAUDE.md "GPU evidence until release"; the real
probe script is run on this GPU-less machine and must refuse (owed on real hardware: the PR body).

R  report [P2-R]: `parse_calibration_report` accepts exactly the probe's one JSON object (keys,
   positive integers, the device asked for, tokens/s = tokens x steps / elapsed, the input kind) and
   types every other output, including each failure the probe reports itself; never a default.
Q  request [P2-Q]: `calibration_request` passes a BLOCKED profile's FTF-0705 code on (BLOCKED_EXTERNAL
   exactly when there is no NVIDIA GPU), refuses an unqualified device and a config it cannot
   measure, and builds the probe arguments from the resolved config, field for field.
M  measure [P2-M]: `measure_preflight_calibration` runs the probe in a separate interpreter with the
   request as its one argument; a timeout or non-zero exit is `calibration_probe_failed`; the REAL
   probe script on this machine (no PyTorch / no CUDA) refuses and records nothing.
S  store [P2-S]: `record_preflight_calibration` refuses a bad actor, worker id or measurement, a
   refused experiment (its code) and a measurement of another config; records one row and one
   content-free audit event; `current_calibrations` keeps the newest per device, with an explicit
   organization predicate.
E  estimate [P2-E]: a measurement of the very device (same UUID, model and driver) becomes its
   throughput: the duration and cost minimum become numbers equal to FTF-0806's own formula; a
   changed driver or model is `calibration_stale`, another device's is `calibration_unavailable`;
   the summary counts measured devices; a new measurement changes the inputs digest (Law 15).
W  worker [P2-W]: `run_preflight_calibration` stops at a refused experiment, a missing artifact, a
   BLOCKED machine, an artifact that fails verification and a failed measurement, recording nothing;
   records exactly the measurement otherwise; removes the verified files in every case. The
   `preflight-calibration` entry: usage errors, exit 0 / 3, the wiring.
C  contract [P2-C]: estimates with calibrations validate against `TrainingEstimate`; migration 0053
   (offline): revision chain, ENABLE + FORCE RLS, tenant policy, SELECT + INSERT grant, guard, immutability.
F  fault-injected copies of the measurement and estimate modules, each turning this suite RED.

Run: `uv run python3 tests/tasks/test_ftf_0703_p2.py`
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0702 as t702  # noqa: E402
import test_ftf_0703 as t703  # noqa: E402
import test_ftf_0806 as t806  # noqa: E402
from workers.training import compute_estimation as ce  # noqa: E402
from workers.training import preflight_calibration as pc  # noqa: E402
from workers.training import preflight_calibration_recording as rec  # noqa: E402
from workers.training import training_config_schema as schema  # noqa: E402
from workers.training.nvidia_environment_validation import (  # noqa: E402
    CommandResult,
    RealHostAccess,
)

from app.training import preflight_calibration_store as store  # noqa: E402
from app.training import training_estimate as est  # noqa: E402
from app.training.auto_inputs_store import RecordingActor  # noqa: E402
from app.training.training_experiment_store import TrainingExperimentError  # noqa: E402

CID = "FTF-0703-P2"
FAILURES: list[str] = []
CHECKS = [0]
MODULE_PC = ROOT / "workers" / "training" / "preflight_calibration.py"
MODULE_EST = ROOT / "apps" / "api" / "app" / "training" / "training_estimate.py"
MIGRATION = ROOT / "apps" / "api" / "alembic" / "versions" / "0053_preflight_calibrations.py"
NOW = t806.NOW
A100 = t702.profile(81920)
GPU = A100.gpus[0]
SHA = "c" * 64
ORG = uuid.UUID("0a000000-0000-4000-8000-00000000000a")
PROJECT = uuid.UUID("0c000000-0000-4000-8000-00000000000c")
EXP = uuid.UUID(t703.EXP_ID)
ACTOR = RecordingActor("training-worker", "req-p2")


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}-{tag}] {description}")


# ---------------------------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------------------------


def doc(**over: Any) -> dict[str, Any]:
    return json.loads(schema.canonical_config_json(t806.resolved(**over).doc))


def request(m: Any = pc, **over: Any) -> Any:
    out = m.calibration_request(
        A100, device_index=0, doc=doc(), config_sha256=SHA, model_dir="/w/m"
    )
    assert isinstance(out, m.CalibrationRequest), out
    return out


def report(**over: Any) -> dict[str, Any]:
    tokens = 2 * 2048
    elapsed = 4_000_000_000
    values: dict[str, Any] = {
        "ok": True,
        "device_name": GPU.name,
        "torch_version": "2.4.0",
        "cuda_version": "12.4",
        "tokens_per_step": tokens,
        "measured_steps": pc.MEASURED_STEPS,
        "elapsed_ns": elapsed,
        "tokens_per_second": tokens * pc.MEASURED_STEPS * 1_000_000_000 // elapsed,
        "peak_memory_bytes": 30 * 1024**3,
        "input_kind": pc.INPUT_KIND,
    }
    values.update(over)
    return values


def text(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def parsed(m: Any = pc, raw: Any = None, req: Any = None) -> Any:
    return m.parse_calibration_report(
        text(report()) if raw is None else raw, req or request(m), measured_at=NOW
    )


def code(result: Any) -> str | None:
    return result.code if getattr(result, "status", None) == "BLOCKED" else None


def measured(**over: Any) -> pc.MeasuredCalibration:
    good = parsed()
    assert isinstance(good, pc.MeasuredCalibration), good
    values = {**good.__dict__, **over}
    return pc.MeasuredCalibration(**values)


# ---------------------------------------------------------------------------------------------
# R: the report
# ---------------------------------------------------------------------------------------------


def part_r(m: Any = pc) -> None:
    raw = text(report())
    got = parsed(m, raw)
    check(
        "R1",
        f"a valid report is a measurement ({got})",
        type(got).__name__ == "MeasuredCalibration",
    )
    if type(got).__name__ != "MeasuredCalibration":
        return
    check(
        "R1",
        "every field from the report or the request, nothing defaulted",
        got.config_sha256 == SHA
        and got.device_uuid == GPU.uuid
        and got.device_name == GPU.name
        and got.driver_version == GPU.driver_version
        and got.cuda_version == "12.4"
        and got.torch_version == "2.4.0"
        and got.tokens_per_second == 8192
        and got.tokens_per_step == 4096
        and got.measured_steps == pc.MEASURED_STEPS
        and got.elapsed_ns == 4_000_000_000
        and got.peak_memory_bytes == 30 * 1024**3
        and got.measured_at == NOW
        and got.probe_sha256 == pc.CALIBRATION_PROBE_SHA256
        and got.report_sha256 == hashlib.sha256(raw.encode()).hexdigest(),
    )
    check(
        "R1",
        "the measurement's own record is every field, exactly",
        got.to_dict()
        == {
            "status": "MEASURED",
            "config_sha256": SHA,
            "device_uuid": GPU.uuid,
            "device_name": GPU.name,
            "driver_version": GPU.driver_version,
            "cuda_version": "12.4",
            "torch_version": "2.4.0",
            "tokens_per_second": 8192,
            "tokens_per_step": 4096,
            "measured_steps": pc.MEASURED_STEPS,
            "elapsed_ns": 4_000_000_000,
            "peak_memory_bytes": 30 * 1024**3,
            "probe_sha256": pc.CALIBRATION_PROBE_SHA256,
            "report_sha256": hashlib.sha256(raw.encode()).hexdigest(),
            "measured_at": NOW.isoformat(),
        },
    )
    padded = raw[:-1] + " " * (pc.MAX_REPORT_CHARS - len(raw)) + "}"
    check(
        "R1",
        "a valid report of exactly the size limit is read",
        len(padded) == pc.MAX_REPORT_CHARS and code(parsed(m, padded)) is None,
    )
    over = raw[:-1] + " " * (pc.MAX_REPORT_CHARS + 1 - len(raw)) + "}"
    check(
        "R1",
        "a valid report one character over the limit is refused",
        len(over) == pc.MAX_REPORT_CHARS + 1
        and code(parsed(m, over)) == "calibration_probe_unparseable",
    )
    empty = parsed(m, "")
    check(
        "R1",
        "a refusal carries its own detail",
        getattr(empty, "detail", None) == "the probe did not print one JSON object"
        and empty.to_dict()
        == {
            "status": "BLOCKED",
            "code": "calibration_probe_unparseable",
            "detail": "the probe did not print one JSON object",
            "blocked_external": False,
        },
    )
    script = pc.CALIBRATION_PROBE_SCRIPT
    check(
        "R1",
        "FTF-0705-F1: CUDA enumerates in PCI bus order (FTF-0705's numbering) before it initializes",
        calibration_device_order() == ["PCI_BUS_ID"],
    )
    check(
        "R1",
        "the timer stops only after the device is synchronized, and starts after warm-up and a sync",
        script.index("torch.cuda.synchronize(device)\n    torch.cuda.reset_peak_memory_stats")
        < script.index("started = time.perf_counter_ns()")
        < script.index('for _ in range(args["measured_steps"])')
        < script.rindex(
            "torch.cuda.synchronize(device)\n    elapsed = time.perf_counter_ns() - started"
        ),
    )
    check(
        "R1",
        "the probe digest is the script's sha256",
        pc.CALIBRATION_PROBE_SHA256
        == hashlib.sha256(pc.CALIBRATION_PROBE_SCRIPT.encode()).hexdigest(),
    )
    check(
        "R1",
        "surrounding white space is tolerated, the digest is of the stripped text",
        getattr(parsed(m, "  " + raw + "\n"), "report_sha256", None)
        == hashlib.sha256(raw.encode()).hexdigest(),
    )
    cases: list[tuple[str, Any, str]] = [
        ("empty", "", "calibration_probe_unparseable"),
        ("two lines", raw + "\n" + raw, "calibration_probe_unparseable"),
        ("too long", " " * 10 + "x" * (pc.MAX_REPORT_CHARS + 1), "calibration_probe_unparseable"),
        (
            "a padded failure name",
            text({"ok": False, "error": " calibration_oom"}),
            "calibration_probe_unparseable",
        ),
        (
            "an upper-case failure name",
            text({"ok": False, "error": "CALIBRATION_OOM"}),
            "calibration_probe_unparseable",
        ),
        (
            "a padded input kind",
            text(report(input_kind=" " + pc.INPUT_KIND)),
            "calibration_inconsistent",
        ),
        (
            "an upper-case input kind",
            text(report(input_kind=pc.INPUT_KIND.upper())),
            "calibration_inconsistent",
        ),
        ("not JSON", "{", "calibration_probe_unparseable"),
        ("a list", "[1]", "calibration_probe_unparseable"),
        (
            "unknown failure",
            text({"ok": False, "error": "something"}),
            "calibration_probe_unparseable",
        ),
        (
            "failure with more keys",
            text({"ok": False, "error": "calibration_oom", "x": 1}),
            "calibration_probe_unparseable",
        ),
        (
            "a missing key",
            text({k: v for k, v in report().items() if k != "peak_memory_bytes"}),
            "calibration_probe_unparseable",
        ),
        ("an extra key", text({**report(), "x": 1}), "calibration_probe_unparseable"),
        ("ok is 1", text(report(ok=1)), "calibration_probe_unparseable"),
        (
            "device of another model",
            text(report(device_name="Tesla T4")),
            "calibration_device_mismatch",
        ),
        (
            "another tokens per step",
            text(report(tokens_per_step=4095, tokens_per_second=4095 * 8 // 4)),
            "calibration_inconsistent",
        ),
        (
            "another step count",
            text(report(measured_steps=7, tokens_per_second=4096 * 7 // 4)),
            "calibration_inconsistent",
        ),
        (
            "a rate that is not tokens over time",
            text(report(tokens_per_second=8193)),
            "calibration_inconsistent",
        ),
        (
            "another input kind",
            text(report(input_kind="training_records")),
            "calibration_inconsistent",
        ),
    ]
    for error in sorted(pc._PROBE_ERRORS):
        cases.append((f"the probe's own {error}", text({"ok": False, "error": error}), error))
    for key in (
        "tokens_per_step",
        "measured_steps",
        "elapsed_ns",
        "tokens_per_second",
        "peak_memory_bytes",
    ):
        for bad in (0, -1, 1.5, True, "8", None):
            cases.append(
                (f"{key}={bad!r}", text(report(**{key: bad})), "calibration_probe_unparseable")
            )
    cases.append(
        (
            "peak memory past BIGINT",
            text(report(peak_memory_bytes=2**63)),
            "calibration_probe_unparseable",
        )
    )
    check(
        "R2",
        "peak memory exactly at the BIGINT bound is read",
        code(parsed(m, text(report(peak_memory_bytes=2**63 - 1)))) is None,
    )
    for key in ("device_name", "torch_version", "cuda_version"):
        for bad in ("", None, 3):
            cases.append(
                (f"{key}={bad!r}", text(report(**{key: bad})), "calibration_probe_unparseable")
            )
    for label, raw_case, want in cases:
        got = parsed(m, raw_case)
        check(
            "R2",
            f"{label}: {want} ({code(got)})",
            code(got) == want and getattr(got, "blocked_external", None) is False,
        )
    check(
        "R2",
        "every code returned is a declared one",
        all(w in pc.CALIBRATION_BLOCKED_CODES for _, _, w in cases),
    )


# ---------------------------------------------------------------------------------------------
# Q: the request
# ---------------------------------------------------------------------------------------------


def part_q(m: Any = pc) -> None:
    req = request(m)
    d = doc()
    hyper, adapter = d["hyperparameters"], d["adapter"]
    check(
        "Q1",
        "the probe arguments are the resolved config, field for field",
        dict(req.args)
        == {
            "model_dir": "/w/m",
            "device_index": 0,
            "compute_dtype": "bf16",
            "quantization": "none",
            "gradient_checkpointing": hyper["gradient_checkpointing"],
            "lora_rank": adapter["lora_rank"],
            "lora_alpha": adapter["lora_alpha"],
            "lora_dropout": float(adapter["lora_dropout"]),
            "target_modules": list(adapter["target_modules"]),
            "learning_rate": float(hyper["learning_rate"]),
            "micro_batch_size": hyper["micro_batch_size"],
            "max_seq_length": hyper["max_seq_length"],
            "seed": hyper["seed"],
            "warmup_steps": pc.WARMUP_STEPS,
            "measured_steps": pc.MEASURED_STEPS,
        }
        and (
            req.device_index,
            req.device_uuid,
            req.device_name,
            req.driver_version,
            req.config_sha256,
        )
        == (0, GPU.uuid, GPU.name, GPU.driver_version, SHA),
    )
    qd = doc(method="qlora", **{"precision.quantization": "nf4"})
    q = m.calibration_request(A100, device_index=0, doc=qd, config_sha256=SHA, model_dir="/m")
    check(
        "Q1",
        "QLoRA nf4 is measured as configured",
        getattr(q, "args", {}).get("quantization") == "nf4",
    )
    two = t702.profile(81920, devices=(t702.gpu(81920, index=0), t702.gpu(40960, index=1)))
    q = m.calibration_request(two, device_index=1, doc=d, config_sha256=SHA, model_dir="/m")
    check(
        "Q1",
        "the chosen device's own identity",
        getattr(q, "device_uuid", None) == two.gpus[1].uuid
        and q.args["device_index"] == 1
        and q.device_index == 1,
    )
    for c, external in (
        ("nvidia_smi_not_found", True),
        ("gpu_absent", True),
        ("driver_not_loaded", True),
        ("insufficient_vram", False),
    ):
        got = m.calibration_request(
            t703.blocked_env(c), device_index=0, doc=d, config_sha256=SHA, model_dir="/m"
        )
        check(
            "Q2",
            f"a BLOCKED machine ({c}): its code, external={external}",
            code(got) == c
            and got.blocked_external is external
            and got.detail == f"probe failed: {c}",
        )
    unq = t702.profile(81920, devices=(t702.gpu(81920, index=0), t702.gpu(40960, index=1)))
    unq = __import__("dataclasses").replace(unq, qualified_device_indices=(0,))
    for label, prof, index in (
        ("an unqualified device", unq, 1),
        ("a device that does not exist", A100, 5),
        ("a negative index", A100, -1),
        ("a bool index", A100, True),
        ("a string index", A100, "0"),
    ):
        got = m.calibration_request(
            prof, device_index=index, doc=d, config_sha256=SHA, model_dir="/m"
        )
        check(
            "Q3",
            f"{label}: device_not_qualified ({code(got)})",
            code(got) == "device_not_qualified" and got.blocked_external is False,
        )
    got = m.calibration_request(object(), device_index=0, doc=d, config_sha256=SHA, model_dir="/m")
    check(
        "Q3",
        "not an environment result: invalid_calibration_request",
        code(got) == "invalid_calibration_request",
    )
    for label, bad in (
        ("no hyperparameters", {k: v for k, v in d.items() if k != "hyperparameters"}),
        ("no adapter", {k: v for k, v in d.items() if k != "adapter"}),
        ("a non-numeric dropout", {**d, "adapter": {**d["adapter"], "lora_dropout": "x"}}),
        ("full fine-tuning", {**d, "method": "full"}),
        ("fp32", {**d, "precision": {**d["precision"], "compute_dtype": "fp32"}}),
        ("not a mapping", None),
    ):
        got = m.calibration_request(
            A100, device_index=0, doc=bad, config_sha256=SHA, model_dir="/m"
        )
        check(
            "Q4",
            f"{label}: invalid_calibration_request ({code(got)})",
            code(got) == "invalid_calibration_request",
        )


# ---------------------------------------------------------------------------------------------
# M: running the probe
# ---------------------------------------------------------------------------------------------


class ScriptedHost:
    """A simulated GPU host: the scripted result of the preflight probe (CLAUDE.md "GPU evidence
    until release"; never a production path)."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], float]] = []

    def run(self, argv: Any, timeout: float) -> CommandResult:
        self.calls.append((list(argv), timeout))
        return self.result


def part_m(m: Any = pc) -> None:
    req = request(m)
    host = ScriptedHost(CommandResult(0, text(report()) + "\n", ""))
    got = m.measure_preflight_calibration(host, req, measured_at=NOW)
    check(
        "M1",
        "the probe's report becomes the measurement",
        type(got).__name__ == "MeasuredCalibration" and got.tokens_per_second == 8192,
    )
    argv, timeout = host.calls[0]
    check(
        "M1",
        "a separate isolated interpreter, the script, the request as its one JSON argument",
        argv[:4] == [sys.executable, "-I", "-c", pc.CALIBRATION_PROBE_SCRIPT]
        and json.loads(argv[4]) == json.loads(json.dumps(dict(req.args)))
        and len(argv) == 5
        and timeout == pc.PROBE_TIMEOUT_SECONDS,
    )
    m.measure_preflight_calibration(host, req, measured_at=NOW, timeout=12.0)
    check("M1", "the timeout is passed on", host.calls[-1][1] == 12.0)
    for label, result in (
        ("a timeout", CommandResult(None, "", "", timed_out=True)),
        ("a timeout with output", CommandResult(0, text(report()), "", timed_out=True)),
        ("exit 1", CommandResult(1, text(report()), "")),
        ("no interpreter", CommandResult(None, "", "not found")),
    ):
        got = m.measure_preflight_calibration(ScriptedHost(result), req, measured_at=NOW)
        check(
            "M2",
            f"{label}: calibration_probe_failed ({code(got)})",
            code(got) == "calibration_probe_failed",
        )
    got = m.measure_preflight_calibration(
        ScriptedHost(CommandResult(0, "warning\n" + text(report()), "")), req, measured_at=NOW
    )
    check(
        "M2",
        "anything but the one report: unparseable",
        code(got) == "calibration_probe_unparseable",
    )
    compile(pc.CALIBRATION_PROBE_SCRIPT, "<probe>", "exec")
    real = subprocess.run(
        [sys.executable, "-I", "-c", pc.CALIBRATION_PROBE_SCRIPT, json.dumps(dict(req.args))],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    has_torch = (
        subprocess.run(
            [sys.executable, "-I", "-c", "import torch"], capture_output=True, check=False
        ).returncode
        == 0
    )
    want = {
        "ok": False,
        "error": "cuda_unavailable" if has_torch else "training_libraries_unavailable",
    }
    check(
        "M3",
        f"the REAL probe on this GPU-less machine refuses ({real.stdout.strip()[:120]})",
        real.returncode == 0 and json.loads(real.stdout) == want,
    )
    got = m.measure_preflight_calibration(RealHostAccess(), req, measured_at=NOW)
    check(
        "M3",
        f"...and the real measurement is a typed refusal, never a number ({code(got)})",
        code(got) == want["error"],
    )


# ---------------------------------------------------------------------------------------------
# S: the store
# ---------------------------------------------------------------------------------------------


class FakeSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.flushed = 0

    def add(self, row: Any) -> None:
        self.added.append(row)

    def flush(self) -> None:
        self.flushed += 1
        for row in self.added:
            if row.id is None:
                row.id = uuid.UUID(int=len(self.added))


def part_s(m: Any = store) -> None:
    ctx = SimpleNamespace(organization_id=ORG)
    state: dict[str, Any] = {
        "experiment": SimpleNamespace(id=EXP, project_id=PROJECT, config_sha256=SHA)
    }
    audits: list[dict[str, Any]] = []
    asks: list[Any] = []

    def get_exp(session, context, project_id, experiment_id):
        asks.append((context.organization_id, project_id, experiment_id))
        if isinstance(state["experiment"], Exception):
            raise state["experiment"]
        return state["experiment"]

    def audit(session, **kw):
        audits.append(kw)

    with t703.patched(m, {"get_training_experiment": get_exp, "write_audit_event": audit}):

        def record(**over: Any) -> Any:
            args = {
                "project_id": PROJECT,
                "experiment_id": EXP,
                "measured": measured(config_sha256=SHA),
                "worker_id": "gpu-worker-1",
                "actor": ACTOR,
            }
            args.update(over)
            session = FakeSession()
            try:
                return session, m.record_preflight_calibration(session, ctx, **args)
            except m.PreflightCalibrationError as exc:
                return session, exc.code

        session, row = record()
        check(
            "S1",
            "a measurement of the caller's experiment at its config is recorded",
            isinstance(row, m.TrainingPreflightCalibration)
            and session.added == [row]
            and session.flushed == 1,
        )
        mc = measured(config_sha256=SHA)
        check(
            "S1",
            "the row is the measurement, the experiment's own ids and the worker",
            (row.organization_id, row.project_id, row.experiment_id, row.config_sha256)
            == (ORG, PROJECT, EXP, SHA)
            and (
                row.device_uuid,
                row.device_name,
                row.driver_version,
                row.cuda_version,
                row.torch_version,
            )
            == (
                mc.device_uuid,
                mc.device_name,
                mc.driver_version,
                mc.cuda_version,
                mc.torch_version,
            )
            and (
                row.tokens_per_second,
                row.tokens_per_step,
                row.measured_steps,
                row.elapsed_ns,
                row.peak_memory_bytes,
            )
            == (8192, 4096, pc.MEASURED_STEPS, 4_000_000_000, 30 * 1024**3)
            and (row.probe_sha256, row.report_sha256, row.measured_at)
            == (mc.probe_sha256, mc.report_sha256, NOW)
            and (row.worker_id, row.recorded_by) == ("gpu-worker-1", "training-worker")
            and row.recorded_at.tzinfo is not None
            and asks[-1] == (ORG, PROJECT, EXP),
        )
        check(
            "S1",
            "one content-free audit event",
            len(audits) == 1
            and audits[0]["organization_id"] == ORG
            and audits[0]["actor_type"] == "worker"
            and audits[0]["actor_id"] == "training-worker"
            and audits[0]["action"] == "training_preflight_calibration.record"
            and audits[0]["resource_type"] == "training_preflight_calibration"
            and audits[0]["request_id"] == "req-p2"
            and audits[0]["details"]
            == {
                "experiment_id": str(EXP),
                "config_sha256": SHA,
                "tokens_per_second": 8192,
                "report_sha256": mc.report_sha256,
            },
        )
        refusals: list[tuple[str, dict[str, Any], str]] = [
            (
                "another config",
                {"measured": measured(config_sha256="d" * 64)},
                "calibration_config_mismatch",
            ),
            ("not a measurement", {"measured": object()}, "invalid_calibration"),
            (
                "an actor of another type",
                {"actor": SimpleNamespace(actor_id="x", request_id="y")},
                "invalid_actor",
            ),
            ("an empty actor id", {"actor": RecordingActor("", "r")}, "invalid_actor"),
            ("an empty request id", {"actor": RecordingActor("a", "")}, "invalid_actor"),
            ("a long actor id", {"actor": RecordingActor("a" * 201, "r")}, "invalid_actor"),
            ("an empty worker id", {"worker_id": ""}, "invalid_worker_id"),
            ("a worker id with a newline", {"worker_id": "w\n"}, "invalid_worker_id"),
            ("a long worker id", {"worker_id": "w" * 201}, "invalid_worker_id"),
        ]
        for field, bad in (
            ("tokens_per_second", 0),
            ("tokens_per_step", -1),
            ("measured_steps", 0),
            ("elapsed_ns", 0),
            ("peak_memory_bytes", 0),
            ("tokens_per_second", True),
            ("tokens_per_second", 1.5),
            ("config_sha256", "C" * 64),
            ("config_sha256", "c" * 63),
            ("report_sha256", "x" * 64),
            ("probe_sha256", "0" * 64),
            ("probe_sha256", pc.CALIBRATION_PROBE_SHA256.upper()),
            ("probe_sha256", " " + pc.CALIBRATION_PROBE_SHA256[1:]),
            ("device_uuid", ""),
            ("device_name", "a" * 201),
            ("device_uuid", "u" * 129),
            ("driver_version", ""),
            ("cuda_version", "1" * 65),
            ("torch_version", "\x00"),
            ("peak_memory_bytes", 2**63),
            ("elapsed_ns", 2**63),
            ("tokens_per_step", 2**31),
            ("measured_steps", 2**31),
            ("measured_at", NOW.replace(tzinfo=None)),
            ("measured_at", "2026-12-01"),
        ):
            refusals.append(
                (
                    f"{field}={bad!r}",
                    {"measured": measured(**{"config_sha256": SHA, field: bad})},
                    "invalid_calibration",
                )
            )
        before = len(audits)
        for label, over, want in refusals:
            session, got = record(**over)
            check("S2", f"{label}: {want} ({got})", got == want and session.added == [])
        for refused in ("not_found", "config_integrity_failed"):
            state["experiment"] = TrainingExperimentError(refused)
            session, got = record()
            check(
                "S2",
                f"the experiment refused ({refused}): that code, nothing written",
                got == refused and session.added == [],
            )
        check("S2", "no refusal wrote an audit event", len(audits) == before)
        state["experiment"] = SimpleNamespace(id=EXP, project_id=PROJECT, config_sha256=SHA)
        _, row = record(worker_id="w" * 200, actor=RecordingActor("a" * 200, "r" * 200))
        check(
            "S2",
            "the largest storable numbers are accepted",
            isinstance(
                record(
                    measured=measured(
                        config_sha256=SHA,
                        peak_memory_bytes=2**63 - 1,
                        elapsed_ns=2**63 - 1,
                        tokens_per_step=2**31 - 1,
                        measured_steps=2**31 - 1,
                    )
                )[1],
                m.TrainingPreflightCalibration,
            ),
        )
        check(
            "S2",
            "ids of exactly 200 characters are accepted",
            isinstance(row, m.TrainingPreflightCalibration),
        )
        _, row = record(
            measured=measured(
                config_sha256=SHA,
                device_uuid="u" * 128,
                device_name="n" * 200,
                driver_version="d" * 64,
            )
        )
        check(
            "S2",
            "device identity at exactly its column sizes is accepted",
            isinstance(row, m.TrainingPreflightCalibration),
        )

    t0 = NOW
    rows = [
        SimpleNamespace(
            id=uuid.UUID(int=3),
            device_uuid="GPU-b",
            device_name="B",
            driver_version="1",
            tokens_per_second=30,
            peak_memory_bytes=3,
            measured_at=(t0 - timedelta(hours=1)).replace(tzinfo=None),
        ),
        SimpleNamespace(
            id=uuid.UUID(int=2),
            device_uuid="GPU-a",
            device_name="A",
            driver_version="1",
            tokens_per_second=20,
            peak_memory_bytes=2,
            measured_at=t0 - timedelta(hours=2),
        ),
        SimpleNamespace(
            id=uuid.UUID(int=1),
            device_uuid="GPU-a",
            device_name="A",
            driver_version="1",
            tokens_per_second=10,
            peak_memory_bytes=1,
            measured_at=t0 - timedelta(hours=3),
        ),
    ]
    seen: list[Any] = []

    def scoped(session, organization_id, statement):
        seen.append(
            (organization_id, str(statement.compile(compile_kwargs={"literal_binds": True})))
        )
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    with t703.patched(m, {"execute_tenant_scoped": scoped}):
        facts = m.current_calibrations("s", ctx, experiment_id=EXP, config_sha256=SHA)
        m.current_calibrations("s", ctx, experiment_id=EXP, config_sha256="C" * 64)
    check(
        "S3",
        "the newest measurement of each device, sorted by device, times made aware",
        [(f.device_uuid, f.tokens_per_second) for f in facts] == [("GPU-a", 20), ("GPU-b", 30)]
        and all(f.measured_at.tzinfo is not None for f in facts)
        and facts[0].calibration_id == str(uuid.UUID(int=2))
        and facts[1].to_dict()
        == {
            "calibration_id": str(uuid.UUID(int=3)),
            "device_uuid": "GPU-b",
            "device_name": "B",
            "driver_version": "1",
            "tokens_per_second": 30,
            "peak_memory_bytes": 3,
            "measured_at": (t0 - timedelta(hours=1)).isoformat(),
        },
    )
    sql = seen[0][1] if seen else ""
    check(
        "S3",
        "an explicit organization predicate through the tenant guard",
        bool(seen)
        and seen[0][0] == ORG
        and "organization_id" in sql
        and ORG.hex in sql.replace("-", ""),
    )
    table = "training_preflight_calibrations"
    check(
        "S3",
        f"exactly the organization, experiment and config predicates, newest first ({sql})",
        sql.split("WHERE", 1)[-1].strip()
        == f"{table}.organization_id = '{ORG.hex}' AND {table}.experiment_id = '{EXP.hex}' "
        f"AND {table}.config_sha256 = '{SHA}' ORDER BY {table}.measured_at DESC, {table}.id DESC",
    )
    check(
        "S3",
        "the config hash is matched byte for byte",
        len(seen) == 2 and f"config_sha256 = '{'C' * 64}'" in seen[1][1],
    )


# ---------------------------------------------------------------------------------------------
# E: the estimate with a calibration
# ---------------------------------------------------------------------------------------------


def fact(**over: Any) -> store.CalibrationFact:
    values: dict[str, Any] = {
        "calibration_id": str(uuid.UUID(int=7)),
        "device_uuid": GPU.uuid,
        "device_name": GPU.name,
        "driver_version": GPU.driver_version,
        "tokens_per_second": 2048,
        "peak_memory_bytes": 30 * 1024**3,
        "measured_at": NOW - timedelta(days=1),
    }
    values.update(over)
    return store.CalibrationFact(**values)


def part_e(m: Any = est) -> None:
    s = t703.stored(calibrations=(fact(),))
    body = t703.build(m, s)
    dev = body["devices"][0]
    want = ce.estimate_compute(
        ce.recorded_inventory(A100),
        ce.EstimateRequest(
            device_uuid=GPU.uuid,
            config=s.config,
            rate_profile=s.rate,
            budget=s.budget,
            as_of=NOW,
            model=s.auto.model,
            train_record_count=s.auto.tokens.record_count,
            throughput=ce.ThroughputObservation(
                2048, GPU.name, f"preflight_calibration:{uuid.UUID(int=7)}", NOW - timedelta(days=1)
            ),
        ),
    ).to_dict()
    check(
        "E1",
        "the device estimate is FTF-0806's estimate with the measured throughput",
        dev["estimate"] == want,
    )
    hyper = s.config.doc["hyperparameters"]
    seconds = -(-s.auto.tokens.record_count * hyper["max_seq_length"] * hyper["epochs"] // 2048)
    check(
        "E1",
        f"the duration minimum is a number: records x seq x epochs / tokens per second ({dev['estimate']['duration']['min_seconds']})",
        dev["estimate"]["duration"]["min_seconds"] == seconds
        and dev["estimate"]["cost"]["min"] is not None,
    )
    check(
        "E1",
        "the measured parts are no longer unknown",
        {"part": "duration.min", "reason": "throughput_unavailable"} not in dev["unknowns"]
        and {"part": "cost.min", "reason": "throughput_unavailable"} not in dev["unknowns"],
    )
    check(
        "E1",
        "the device names its measurement",
        dev["calibration"]
        == {
            "status": "measured",
            "calibration_id": str(uuid.UUID(int=7)),
            "tokens_per_second": 2048,
            "peak_memory_bytes": 30 * 1024**3,
            "measured_at": (NOW - timedelta(days=1)).isoformat(),
        },
    )
    check(
        "E1",
        "summary: every device measured",
        body["calibration"] == {"status": "measured", "measured_devices": 1, "devices": 1},
    )
    check(
        "E1",
        "the measurement is an input of the estimate",
        body["inputs"]["calibrations"] == [fact().to_dict()],
    )
    base = t703.build(m, t703.stored())
    check(
        "E2",
        "a new measurement changes the inputs digest (Law 15)",
        body["inputs_sha256"] != base["inputs_sha256"],
    )
    check(
        "E2",
        "another measured rate changes it too",
        t703.build(m, t703.stored(calibrations=(fact(tokens_per_second=2049),)))["inputs_sha256"]
        != body["inputs_sha256"],
    )
    for label, f, reason in (
        (
            "a driver changed since the measurement",
            fact(driver_version="560.1"),
            "calibration_stale",
        ),
        (
            "another device model under the same UUID",
            fact(device_name="Tesla T4"),
            "calibration_stale",
        ),
    ):
        got = t703.build(m, t703.stored(calibrations=(f,)))["devices"][0]
        check(
            "E3",
            f"{label}: not used, {reason}",
            got["calibration"]
            == {"status": "unknown", "unknown_reason": reason, "calibration_id": f.calibration_id}
            and got["estimate"]["duration"]["min_seconds"] is None,
        )
    got = t703.build(m, t703.stored(calibrations=(fact(device_uuid="GPU-other"),)))
    check(
        "E3",
        "another device's measurement: calibration_unavailable",
        got["devices"][0]["calibration"]
        == {"status": "unknown", "unknown_reason": "calibration_unavailable"}
        and got["calibration"] == {"status": "unknown", "measured_devices": 0, "devices": 1}
        and got["devices"][0]["estimate"]["duration"]["min_seconds"] is None,
    )
    two = t702.profile(81920, devices=(t702.gpu(81920, index=0), t702.gpu(40960, index=1)))
    got = t703.build(
        m,
        t703.stored(
            auto=t703.auto_inputs(hardware=two), calibrations=(fact(device_uuid=two.gpus[1].uuid),)
        ),
    )
    check(
        "E4",
        "one of two devices measured: partial, each device its own",
        got["calibration"] == {"status": "partial", "measured_devices": 1, "devices": 2}
        and got["devices"][0]["calibration"]["status"] == "unknown"
        and got["devices"][1]["calibration"]["status"] == "measured",
    )
    got = t703.build(m, t703.stored(auto=t703.auto_inputs(hardware=None), calibrations=(fact(),)))
    check(
        "E4",
        "no hardware profile: no device, nothing measured",
        got["calibration"] == {"status": "unknown", "measured_devices": 0, "devices": 0}
        and got["status"] == "BLOCKED",
    )
    got = t703.build(m, t703.stored(calibrations=(fact(),), auto=t703.auto_inputs(tokens=None)))
    check(
        "E4",
        "measured but no token statistics: the duration minimum stays unknown with its reason",
        got["devices"][0]["estimate"]["duration"]["unknown_reason"]
        == "train_record_count_unavailable",
    )


# ---------------------------------------------------------------------------------------------
# W: the worker flow and its entry
# ---------------------------------------------------------------------------------------------


class World:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.calls: list[Any] = []
        self.experiment: Any = SimpleNamespace(
            trainable_artifact_id=uuid.UUID(t806.ART), config_json=doc(), config_sha256=SHA
        )
        self.artifact: Any = SimpleNamespace(id=uuid.UUID(t806.ART))
        self.profile: Any = A100
        self.verify_error: Any = None
        self.measure_result: Any = None
        self.record_error: Any = None
        self.dirs: list[Path] = []

    def names(self) -> dict[str, Any]:
        world = self

        @contextlib.contextmanager
        def scoped(factory, context):
            world.calls.append(("session", factory, context.organization_id))
            yield SimpleNamespace(expunge=lambda obj: world.calls.append(("expunge", obj)))

        def get_exp(session, context, project_id, experiment_id):
            world.calls.append(("experiment", project_id, experiment_id))
            if isinstance(world.experiment, Exception):
                raise world.experiment
            return world.experiment

        def get_art(session, context, artifact_id):
            world.calls.append(("artifact", artifact_id))
            if world.artifact is None:
                raise rec.ArtifactNotFoundError("x")
            return world.artifact

        def validate(requirements, host):
            world.calls.append(("validate", requirements, host))
            return world.profile

        def verify(artifact, *, connection, directory, policy, fetch):
            world.calls.append(("verify", artifact, connection, directory, policy, fetch))
            directory.mkdir(parents=True)
            (directory / "model.safetensors").write_bytes(b"x")
            world.dirs.append(directory)
            if world.verify_error is not None:
                raise world.verify_error

        def record(session, context, **kw):
            world.calls.append(("record", context.organization_id, kw))
            if world.record_error is not None:
                raise world.record_error
            return SimpleNamespace(id=uuid.UUID(int=99))

        return {
            "tenant_scoped_session_for": scoped,
            "get_training_experiment": get_exp,
            "get_artifact": get_art,
            "validate_nvidia_environment": validate,
            "verify_base_artifact": verify,
            "record_preflight_calibration": record,
        }

    def measure(self, host, request, *, measured_at):
        self.calls.append(("measure", host, request, measured_at))
        return self.measure_result


def part_w() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="p2-w-"))
    host = ScriptedHost(CommandResult(0, "", ""))

    def run(world: World, **over: Any) -> Any:
        args: dict[str, Any] = {
            "project_id": PROJECT,
            "experiment_id": EXP,
            "device_index": 0,
            "requirements_for": lambda dtype: ("requirements", dtype),
            "connection": "conn",
            "work_dir": world.work,
            "worker_id": "gpu-worker-1",
            "request_id": "req-1",
            "host": host,
            "measure": world.measure,
            "now": lambda: NOW,
        }
        args.update(over)
        with t703.patched(rec, world.names()):
            return rec.run_preflight_calibration("factory", ORG, **args)

    w = World(tmp)
    w.measure_result = measured(config_sha256=SHA)
    out = run(w)
    kinds = [c[0] for c in w.calls]
    check(
        "W1",
        f"the steps in order ({kinds})",
        kinds
        == [
            "session",
            "experiment",
            "artifact",
            "expunge",
            "validate",
            "verify",
            "measure",
            "session",
            "record",
        ],
    )
    check(
        "W1",
        "validated for the experiment's own precision, on the given host",
        w.calls[4][1] == ("requirements", "bf16") and w.calls[4][2] is host,
    )
    verify_call = w.calls[5]
    check(
        "W1",
        "the artifact verified into a private directory under the work dir",
        verify_call[1] is w.artifact
        and verify_call[2] == "conn"
        and verify_call[3].parent == tmp
        and verify_call[3].name.startswith("preflight-"),
    )
    m_call = w.calls[6]
    check(
        "W1",
        "measured on that host, the request for that device and directory, at now()",
        m_call[1] is host
        and m_call[2].device_uuid == GPU.uuid
        and m_call[2].args["model_dir"] == str(verify_call[3])
        and m_call[2].config_sha256 == SHA
        and m_call[3] == NOW,
    )
    r_call = w.calls[8]
    check(
        "W1",
        "recorded for the caller's organization, experiment and worker",
        r_call[1] == ORG
        and r_call[2]["project_id"] == PROJECT
        and r_call[2]["experiment_id"] == EXP
        and r_call[2]["measured"] is w.measure_result
        and r_call[2]["worker_id"] == "gpu-worker-1"
        and r_call[2]["actor"] == RecordingActor("training-worker", "req-1"),
    )
    check(
        "W1",
        "the outcome names the recorded row",
        out.calibration_id == uuid.UUID(int=99)
        and out.to_dict()["calibration_id"] == str(uuid.UUID(int=99))
        and out.to_dict()["status"] == "MEASURED",
    )
    check(
        "W1", "the verified files are removed", all(not d.exists() for d in w.dirs) and bool(w.dirs)
    )

    def refused(label: str, world: World, want: str, last: str, **over: Any) -> None:
        out = run(world, **over)
        kinds = [c[0] for c in world.calls]
        check(
            "W2",
            f"{label}: {want}, nothing recorded ({out.to_dict()} {kinds})",
            out.calibration_id is None
            and out.result.code == want
            and (last == "record" or "record" not in kinds)
            and kinds[-1] == last,
        )
        check("W2", f"{label}: no verified file left", all(not d.exists() for d in world.dirs))

    w = World(tmp)
    w.experiment = TrainingExperimentError("not_found")
    refused("the experiment refused", w, "not_found", "experiment")
    w = World(tmp)
    w.artifact = None
    refused("the artifact is gone", w, "artifact_not_found", "artifact")
    w = World(tmp)
    w.profile = t703.blocked_env("nvidia_smi_not_found")
    out = run(w)
    check(
        "W2",
        "a machine without an NVIDIA GPU: BLOCKED_EXTERNAL with its code, nothing verified or recorded",
        out.result.code == "nvidia_smi_not_found"
        and out.result.blocked_external is True
        and [c[0] for c in w.calls][-1] == "validate"
        and out.calibration_id is None,
    )
    w = World(tmp)
    w.verify_error = rec.BaseArtifactLoadError("digest_mismatch", "x")
    refused("the artifact fails verification", w, "digest_mismatch", "verify")
    w = World(tmp)
    w.measure_result = pc.CalibrationBlocked("calibration_oom", "oom", False)
    refused("the measurement refused", w, "calibration_oom", "measure")
    w = World(tmp)
    w.measure_result = measured(config_sha256=SHA)
    w.record_error = store.PreflightCalibrationError("calibration_config_mismatch")
    refused("the store refused", w, "calibration_config_mismatch", "record")
    w = World(tmp)
    w.measure_result = measured(config_sha256=SHA)
    w.verify_error = RuntimeError("boom")
    try:
        run(w)
    except RuntimeError:
        raised = True
    else:
        raised = False
    check(
        "W2",
        "an unexpected error propagates, and the files are still removed",
        raised and all(not d.exists() for d in w.dirs),
    )
    w = World(tmp)
    w.measure_result = measured(config_sha256=SHA)
    with t703.patched(rec, {"RealHostAccess": lambda: "the-real-host"}):
        run(w, host=None)
    check(
        "W3",
        "no host given: the real machine, for both validation and measurement",
        w.calls[4][2] == "the-real-host" and w.calls[6][1] == "the-real-host",
    )

    # the entry
    import workers.training.__main__ as entry

    env = {
        "SOVRA_TRAINING_WORK_DIR": str(tmp),
        "SOVRA_TRAINING_WORKER_ID": "gpu-worker-1",
        "SOVRA_DATABASE_URL": "sqlite://",
    }
    from workers.training.object_store_probe import ENV_VARS

    s3 = {
        "scheme": "http",
        "host": "127.0.0.1",
        "port": "9000",
        "region": "us-east-1",
        "access_key": "a",
        "secret_key": "s",
        "bucket": "b",
    }
    env.update({v: s3[k] for k, v in ENV_VARS.items()})
    argv = [
        "preflight-calibration",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--experiment-id",
        str(EXP),
        "--artifact-bucket",
        "art",
        "--tenant-key-prefix",
        "org/",
        "--device-index",
        "0",
        "--min-gpu-vram-gb",
        "16",
        "--min-free-storage-gb",
        "1",
    ]
    seen: list[Any] = []

    def fake_run(factory, organization_id, **kw):
        seen.append((organization_id, kw))
        req = kw["requirements_for"]("fp16")
        seen.append(req)
        return rec.CalibrationRun(state["result"], state["id"])

    state: dict[str, Any] = {"result": measured(config_sha256=SHA), "id": uuid.UUID(int=5)}

    def call(args: list[str], environ: dict[str, str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        import workers.training.preflight_calibration_recording as module

        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            t703.patched(module, {"run_preflight_calibration": fake_run}),
        ):
            code_ = entry.main(args, environ, host)
        return code_, out.getvalue(), err.getvalue()

    rc, out, err = call(argv, env)
    check(
        "W4",
        f"recorded: exit 0 and the measurement printed ({rc} {err[-200:]})",
        rc == 0 and json.loads(out)["calibration_id"] == str(uuid.UUID(int=5)),
    )
    kw = seen[0][1]
    check(
        "W4",
        "the entry passes the ids, device, work dir, worker and host",
        seen[0][0] == ORG
        and kw["project_id"] == PROJECT
        and kw["experiment_id"] == EXP
        and kw["device_index"] == 0
        and kw["work_dir"] == tmp
        and kw["worker_id"] == "gpu-worker-1"
        and kw["host"] is host
        and kw["request_id"].startswith("preflight-calibration-"),
    )
    req = seen[1]
    check(
        "W4",
        "the requirements: the given VRAM and storage, bf16 only when the config is bf16",
        req.min_gpu_vram_gb == 16
        and req.require_bf16 is False
        and req.min_free_storage_bytes == 1024**3
        and req.storage_path == str(tmp)
        and req.allow_development_host is False,
    )
    state["result"], state["id"] = measured(config_sha256=SHA), uuid.UUID(int=5)
    seen.clear()
    call([*argv, "--allow-development-host"], env)
    check(
        "W4",
        "--allow-development-host reaches the requirements",
        len(seen) == 2 and seen[1].allow_development_host is True,
    )
    state["result"], state["id"] = (
        pc.CalibrationBlocked("nvidia_smi_not_found", "no gpu", True),
        None,
    )
    rc, out, err = call(argv, env)
    check(
        "W4",
        f"refused: exit 3 and the typed refusal printed ({rc})",
        rc == 3
        and json.loads(out)
        == {
            "status": "BLOCKED",
            "code": "nvidia_smi_not_found",
            "detail": "no gpu",
            "blocked_external": True,
        },
    )
    for label, args, environ in (
        (
            "a non-canonical organization id",
            [a if a != str(ORG) else str(ORG).upper() for a in argv],
            env,
        ),
        ("no worker id", argv, {k: v for k, v in env.items() if k != "SOVRA_TRAINING_WORKER_ID"}),
        (
            "a work dir that does not exist",
            argv,
            {**env, "SOVRA_TRAINING_WORK_DIR": str(tmp / "nope")},
        ),
        ("no database URL", argv, {k: v for k, v in env.items() if k != "SOVRA_DATABASE_URL"}),
        ("no object store", argv, {k: v for k, v in env.items() if k not in ENV_VARS.values()}),
        ("VRAM 0", [a if a != "16" else "0" for a in argv], env),
    ):
        seen.clear()
        rc, out, err = call(args, environ)
        check(
            "W5",
            f"{label}: usage error, exit 2, nothing run ({rc} {err[-120:]})",
            rc == 2 and seen == [] and json.loads(err)["status"] == "USAGE_ERROR",
        )
    # The parser this task extended: its existing branches parse exactly as before.
    scope = [
        "--context",
        "c",
        "--namespace",
        "n",
        "--organization-id",
        str(ORG),
        "--project-id",
        str(PROJECT),
        "--lease-id",
        "l",
    ]
    logs = entry._parser().parse_args(["byoc-kubernetes", "logs", *scope, "--limit-bytes", "10"])
    check("W6", "byoc logs keeps --limit-bytes", logs.limit_bytes == 10)
    for op in ("status", "cancel"):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                entry._parser().parse_args(["byoc-kubernetes", op, *scope, "--limit-bytes", "10"])
        except SystemExit:
            refused = True
        else:
            refused = False
        check("W6", f"byoc {op} has no --limit-bytes", refused)
    main_src = (ROOT / "workers" / "training" / "__main__.py").read_text(encoding="utf-8")
    check(
        "W6",
        "the entry declares the command and its handler",
        '"preflight-calibration"' in main_src
        and "set_defaults(handler=_preflight_calibration)" in main_src,
    )


# ---------------------------------------------------------------------------------------------
# C: contract and migration
# ---------------------------------------------------------------------------------------------


class OpRecorder:
    """Records what the migration asks Alembic to do (offline; the real DDL is the integration
    proof)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: self.calls.append((name, args))


def migration_calls(fn: str) -> list[tuple[str, Any]]:
    import importlib.util

    spec = importlib.util.spec_from_file_location("mig0053", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recorder = OpRecorder()
    module.op = recorder
    getattr(module, fn)()
    return recorder.calls


def part_c() -> None:
    up = migration_calls("upgrade")
    sqls = [args[0] for name, args in up if name == "execute"]
    check(
        "C3",
        "upgrade creates the one table",
        [args[0] for name, args in up if name == "create_table"]
        == ["training_preflight_calibrations"],
    )
    check(
        "C3",
        f"upgrade runs the guard, immutability, grant, RLS and policy statements ({len(sqls)})",
        len(sqls) == 8
        and any(
            q.startswith("CREATE FUNCTION training_preflight_calibrations_insert_guard()")
            for q in sqls
        )
        and 'GRANT SELECT, INSERT ON training_preflight_calibrations TO "sovra_app"' in sqls
        and "ALTER TABLE training_preflight_calibrations FORCE ROW LEVEL SECURITY" in sqls
        and any(
            q.startswith("CREATE POLICY tenant_isolation ON training_preflight_calibrations")
            for q in sqls
        ),
    )
    down = migration_calls("downgrade")
    check(
        "C3",
        "downgrade removes the policy, grant, triggers, functions, indexes and the table",
        [name for name, _ in down].count("execute") == 6
        and ("drop_table", ("training_preflight_calibrations",)) in down
        and sum(1 for name, _ in down if name == "drop_index") == 2
        and (
            "execute",
            ("DROP POLICY IF EXISTS tenant_isolation ON training_preflight_calibrations",),
        )
        in down,
    )
    two = t702.profile(81920, devices=(t702.gpu(81920, index=0), t702.gpu(40960, index=1)))
    for label, body in (
        ("measured", t703.build(s=t703.stored(calibrations=(fact(),)))),
        ("stale", t703.build(s=t703.stored(calibrations=(fact(driver_version="1"),)))),
        (
            "partial",
            t703.build(
                s=t703.stored(
                    auto=t703.auto_inputs(hardware=two),
                    calibrations=(fact(device_uuid=two.gpus[1].uuid),),
                )
            ),
        ),
        ("unmeasured", t703.build()),
    ):
        check(
            "C1",
            f"the {label} estimate validates against TrainingEstimate",
            t703.valid("TrainingEstimate", body),
        )
    bad = t703.build(s=t703.stored(calibrations=(fact(),)))
    bad["devices"][0]["calibration"]["status"] = "guessed"
    check(
        "C1",
        "the schema refuses an undeclared calibration status",
        not t703.valid("TrainingEstimate", bad),
    )
    src = MIGRATION.read_text(encoding="utf-8")
    check(
        "C2",
        "revision 0053 on 0052_compute_reconciliations (control-plane number)",
        'revision = "0053_preflight_calibrations"' in src
        and 'down_revision = "0052_compute_reconciliations"' in src,
    )
    for stmt in (
        "ALTER TABLE training_preflight_calibrations ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE training_preflight_calibrations FORCE ROW LEVEL SECURITY",
        "CREATE POLICY tenant_isolation ON training_preflight_calibrations FOR ALL ",
        'GRANT SELECT, INSERT ON training_preflight_calibrations TO "{APP_ROLE_NAME}"',
        "BEFORE UPDATE OR DELETE ",
        "BEFORE INSERT ON {TABLE}",
        "e_sha IS DISTINCT FROM NEW.config_sha256",
        "e_project IS DISTINCT FROM NEW.project_id",
    ):
        check("C2", f"migration: {stmt[:60]}", stmt in src)
    check(
        "C2",
        "the policy is the tenant predicate, never allow-all",
        "USING (organization_id = {_TENANT}) WITH CHECK (organization_id = {_TENANT})" in src
        and re.search(r"USING \(true\)", src) is None,
    )
    check("C2", "no UPDATE or DELETE grant", re.search(r"GRANT [^\n]*(UPDATE|DELETE)", src) is None)


# ---------------------------------------------------------------------------------------------
# F: faults
# ---------------------------------------------------------------------------------------------


def calibration_device_order() -> list[str | None]:
    """Runs the calibration script against stand-in torch/transformers/peft modules and returns
    the CUDA_DEVICE_ORDER that `torch.cuda.is_available()` (CUDA's initialization) saw."""
    seen: list[str | None] = []
    torch = ModuleType("torch")
    torch.cuda = SimpleNamespace(  # type: ignore[attr-defined]
        is_available=lambda: seen.append(os.environ.get("CUDA_DEVICE_ORDER")) or False
    )
    saved = {name: sys.modules.get(name) for name in ("torch", "transformers", "peft")}
    saved_order = os.environ.pop("CUDA_DEVICE_ORDER", None)
    saved_argv = sys.argv
    sys.modules.update(
        {"torch": torch, "transformers": ModuleType("transformers"), "peft": ModuleType("peft")}
    )
    sys.argv = ["-c", json.dumps({"device_index": 0})]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                exec(compile(pc.CALIBRATION_PROBE_SCRIPT, "<calibration>", "exec"), {})  # noqa: S102
            except SystemExit:
                pass
    finally:
        sys.argv = saved_argv
        os.environ.pop("CUDA_DEVICE_ORDER", None)
        if saved_order is not None:
            os.environ["CUDA_DEVICE_ORDER"] = saved_order
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    return seen


def load_copy(
    path: Path, patches: list[tuple[str, str]], name: str, share: dict[str, Any]
) -> ModuleType:
    source = path.read_text(encoding="utf-8")
    for old, new in patches:
        if source.count(old) != 1:
            raise AssertionError(f"{name}: patch occurs {source.count(old)} times: {old!r}")
        source = source.replace(old, new)
    module = ModuleType(f"fault_{name}")
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, f"<{name}>", "exec"), module.__dict__)  # noqa: S102
    finally:
        del sys.modules[module.__name__]
    module.__dict__.update(share)
    return module


PC_FAULTS = [
    (
        "device_mismatch_accepted",
        [('    if report["device_name"] != request.device_name:\n', "    if False:\n")],
    ),
    ("rate_not_checked", [('        or report["tokens_per_second"] != rate\n', "")]),
    (
        "probe_failure_ignored",
        [("    if result.returncode != 0:\n", "    if result.returncode is None:\n")],
    ),
    ("timeout_ignored", [("    if result.timed_out:\n", "    if False:\n")]),
    (
        "blocked_not_external",
        [("blocked_external=blocked_by_gpu_absence(profile),", "blocked_external=False,")],
    ),
    (
        "unqualified_device_measured",
        [("device_index not in profile.qualified_device_indices", "device_index < 0")],
    ),
]
EST_FAULTS = [
    (
        "stale_calibration_used",
        [
            (
                "    if fact.device_name != device.name or fact.driver_version != device.driver_version:\n",
                "    if False:\n",
            )
        ],
    ),
    (
        "any_device_calibration",
        [
            (
                "fact = next((f for f in facts if f.device_uuid == device.uuid), None)",
                "fact = next(iter(facts), None)",
            )
        ],
    ),
    (
        "calibrations_not_in_digest",
        [
            (
                '"calibrations": [fact.to_dict() for fact in stored.calibrations],',
                '"calibrations": [],',
            )
        ],
    ),
]


def run_parts(parts: list[Any], m: ModuleType) -> int:
    start = len(FAILURES)
    for part in parts:
        try:
            part(m)
        except Exception as exc:  # noqa: BLE001
            FAILURES.append(f"FAIL [{CID}-F] {part.__name__} raised {type(exc).__name__}: {exc}")
    caught = len(FAILURES) - start
    del FAILURES[start:]
    return caught


def part_f() -> None:
    share_pc = {
        "CalibrationRequest": pc.CalibrationRequest,
        "MeasuredCalibration": pc.MeasuredCalibration,
        "CalibrationBlocked": pc.CalibrationBlocked,
    }
    for name, patches in PC_FAULTS:
        fault = load_copy(MODULE_PC, patches, name, share_pc)
        check(
            "F", f"fault {name} turns the suite RED", run_parts([part_r, part_q, part_m], fault) > 0
        )
    share_est = {
        "StoredInputs": est.StoredInputs,
        "TrainingEstimateError": est.TrainingEstimateError,
    }
    for name, patches in EST_FAULTS:
        fault = load_copy(MODULE_EST, patches, name, share_est)
        check("F", f"fault {name} turns the suite RED", run_parts([part_e], fault) > 0)


def main() -> None:
    part_r()
    part_q()
    part_m()
    part_s()
    part_e()
    part_w()
    part_c()
    part_f()
    if FAILURES:
        print(f"{CID} preflight calibration proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} preflight calibration proof: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
