#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-0809-P3 -- the orphan sweeper as a deployed, independent, periodic process (Section 70.3;
Control-plane rulings 2026-12-02: the local lease-store half in the compact placement, plain keys,
compose healthcheck + stderr alerts, no table).

workers/training/orphan_resource_sweeper.py (`sweep_local`, `_gpu_check`, `liveness_healthy`):
  G  each pass compares the host's GPU compute processes (device UUIDs only) with the active local
     leases of the swept organizations: a device with a process and no such lease is alerted
     `unattributed_gpu_process` (its UUID only; never killed); no NVIDIA tool on the host is
     BLOCKED_EXTERNAL (said, not BLOCKED); an unreadable process list or lease list attributes
     nothing and makes the pass BLOCKED (`inventory_unreadable` / `lease_store_unavailable`).
  L  the liveness rule: healthy while the last pass ended SWEPT no more than three intervals ago.
workers/training/__main__.py (`device-lease sweep`):
  P  the probe: FTF-0802-F1's one compute-process query and parser (`--query-compute-apps=
     gpu_uuid,pid`, FTF-0809-P3-F1), device UUIDs only (the pid never leaves the parser); missing
     binary = absent; a failure, timeout or malformed line = unreadable.
  W  with SOVRA_SWEEP_LIVENESS_FILE each pass writes {"at", "status"} atomically (no organization,
     lease or device); unwritable = exit 3; each pass is bounded by SIGALRM at 5 x --every.
  B  --every bounds 10..3600 pinned; the live caller wires the probe and the lease store.
infra/internal (compose `orphan-sweeper`, factory/run.sh `sweeper`, sweeper.sh, sweeper_health.py):
  I  the service runs the role with sovra_worker only (FTF-R008-P3c), the liveness file on its own tmpfs, the
     healthcheck reads it; nothing depends on its health; the role dispatch and the health script.
  M  each pin RED on its mutant.

Live: tests/integration/test_ftf_0809_p3_sweeper_service.py (compose, nobody invokes the CLI).

Run: `uv run python3 tests/tasks/test_ftf_0809_p3.py`
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import types
import warnings
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.__main__ as worker  # noqa: E402
import workers.training.orphan_resource_sweeper as sw  # noqa: E402
from packages.security.content_free_telemetry import emit_event  # noqa: E402
from workers.training.nvidia_environment_validation import CommandResult  # noqa: E402

CID = "FTF-0809-P3"
CHECKS = [0]
FAILURES: list[str] = []
REAL_SW = sw
REAL_WORKER = worker


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}/{tag}] {description}")


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


t9 = _load("t0809_for_0809p3", "tests/tasks/test_ftf_0809.py")
ORG, ORG_B = t9.t4.ORG, t9.t4.OTHER_ORG
GPU_A = "GPU-11111111-2222-4333-8444-555555555555"
GPU_B = "GPU-aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
GPU_C = "GPU-99999999-8888-4777-8666-555555555555"


class Alerts:
    def __init__(self) -> None:
        self.raised: list[Any] = []

    async def raise_alert(self, alert: Any) -> None:
        self.raised.append(alert)


def local(
    orgs: tuple[str, ...],
    module: Any,
    gpu: Any = "none",
    devices: Any = None,
    claims_for: Any = None,
    port: Any = None,
) -> tuple[Any, Alerts]:
    alerts = Alerts()
    w = t9.world()
    holders: dict[str, Any] = {}
    claims = t9.Claims(holders=holders)
    kw: dict[str, Any] = {}
    if gpu != "none":
        kw["gpu_devices"] = gpu
        kw["active_devices_for"] = devices if devices is not None else (lambda org: frozenset())
    result = asyncio.run(
        module.sweep_local(
            orgs,
            request_id="sweep-p3",
            claims_for=claims_for or (lambda org: claims),
            port_for=lambda org: port or t9.LocalPort(claims.holders),
            store_for=lambda org: w.store,
            alerts=alerts,
            termination_alerts=w.termination_alerts,
            sleep=t9._no_sleep,
            **kw,
        )
    )
    return result, alerts


def codes(alerts: Alerts) -> list[str]:
    return [a.code for a in alerts.raised]


def raising(exc: BaseException) -> Any:
    def call(*_args: Any) -> Any:
        raise exc

    return call


# --- G: the GPU-process check --------------------------------------------------------------------


def section_g(module: Any = sw) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is REAL_SW:
            check(tag, description, condition)

    leased = {ORG: frozenset({GPU_A}), ORG_B: frozenset({GPU_B})}
    result, alerts = local(
        (ORG, ORG_B),
        module,
        gpu=lambda: frozenset({GPU_A, GPU_B, GPU_C}),
        devices=lambda org: leased[org],
    )
    out = result.to_dict()
    pin(
        "G1",
        f"a device with a process and no lease of the swept organizations is alerted ({out})",
        codes(alerts) == ["unattributed_gpu_process"]
        and alerts.raised[0].device_uuid == GPU_C
        and (alerts.raised[0].organization_id, alerts.raised[0].lease_id) == (None, None)
        and out["gpu_processes"] == {"check": "checked", "unattributed_devices": 1}
        and out["status"] == "SWEPT"
        and result.needs_attention,
    )
    event = emit_event("sweeper_alert", alerts.raised[0].to_dict())
    pin(
        "G2",
        f"the alert passes the closed telemetry schema with the device UUID only ({event.fields})",
        dict(event.fields)
        == {
            "request_id": "sweep-p3",
            "provider": "local_nvidia",
            "code": "unattributed_gpu_process",
            "device_uuid": GPU_C,
        },
    )
    result, alerts = local(
        (ORG, ORG_B), module, gpu=lambda: frozenset({GPU_A, GPU_B}), devices=lambda o: leased[o]
    )
    pin(
        "G3",
        "devices leased by any swept organization are not alerted (the union of the organizations)",
        codes(alerts) == []
        and result.to_dict()["gpu_processes"] == {"check": "checked", "unattributed_devices": 0}
        and not result.needs_attention,
    )
    result, alerts = local(
        (ORG,), module, gpu=lambda: frozenset({GPU_B}), devices=lambda o: leased[o]
    )
    pin(
        "G3b",
        "a device leased by an organization this host does not sweep IS alerted (the limit: no "
        "lease in the swept organizations)",
        codes(alerts) == ["unattributed_gpu_process"] and alerts.raised[0].device_uuid == GPU_B,
    )
    result, alerts = local(
        (ORG,),
        module,
        gpu=lambda: frozenset({GPU_C, GPU_A, GPU_B}),
        devices=lambda o: frozenset(),
    )
    pin(
        "G4",
        "several unattributed devices: one alert each, in UUID order",
        [a.device_uuid for a in alerts.raised] == sorted([GPU_A, GPU_B, GPU_C])
        and result.unattributed_devices == 3,
    )
    result, alerts = local((ORG,), module, gpu=raising(sw.GpuProcessesAbsent()))
    pin(
        "G5",
        "no NVIDIA tool on this host: BLOCKED_EXTERNAL, said, no alert, the pass not BLOCKED",
        result.to_dict()["gpu_processes"]["check"] == "BLOCKED_EXTERNAL"
        and result.to_dict()["status"] == "SWEPT"
        and codes(alerts) == [],
    )
    for why, probe in (
        ("the probe fails", raising(RuntimeError("nvidia-smi failed"))),
        ("the probe answers a list", lambda: [GPU_A]),
        ("the probe answers a non-string", lambda: frozenset({5})),
    ):
        result, alerts = local((ORG,), module, gpu=probe, devices=lambda o: frozenset({GPU_A}))
        pin(
            f"G6 {why}",
            f"{why}: inventory_unreadable, nothing attributed, the pass BLOCKED",
            codes(alerts) == ["inventory_unreadable"]
            and result.to_dict()["gpu_processes"]
            == {"check": "inventory_unreadable", "unattributed_devices": 0}
            and result.to_dict()["status"] == "BLOCKED",
        )
    for why, devices in (
        ("the lease list fails", raising(RuntimeError("db down"))),
        ("the lease list is not a frozenset", lambda o: {GPU_A}),
    ):
        result, alerts = local((ORG,), module, gpu=lambda: frozenset({GPU_C}), devices=devices)
        pin(
            f"G7 {why}",
            f"{why}: lease_store_unavailable, no unattributed alert, the pass BLOCKED",
            codes(alerts) == ["lease_store_unavailable"]
            and result.to_dict()["gpu_processes"]["check"] == "lease_store_unavailable"
            and result.to_dict()["status"] == "BLOCKED",
        )
    order: list[str] = []
    lease_x = "7d3c1e2a-0809-4003-8000-000000000001"
    holders: dict[str, Any] = {lease_x: ["holder-x", "active"]}
    claims = t9.Claims(unbeaten=[lease_x], holders=holders)

    def ordered_probe() -> frozenset[str]:
        order.append("probe:" + holders[lease_x][1])
        return frozenset()

    local(
        (ORG,),
        module,
        gpu=ordered_probe,
        devices=lambda o: frozenset(),
        claims_for=lambda o: claims,
        port=t9.LocalPort(holders),
    )
    pin(
        "G8",
        f"the GPU check runs after this pass's terminations ({order})",
        order == ["probe:released"],
    )
    result, alerts = local((), module, gpu=lambda: frozenset({GPU_C}))
    pin(
        "G9",
        "no organization configured: the GPU check does not run (the pass is already BLOCKED)",
        result.to_dict()["gpu_processes"]["check"] == "not_run"
        and codes(alerts) == ["organizations_not_configured"],
    )
    for why, kw in (
        ("only the probe", {"gpu_devices": lambda: frozenset({GPU_C})}),
        ("only the lease reader", {"active_devices_for": lambda org: frozenset()}),
    ):
        w = t9.world()
        holders = {}
        claims = t9.Claims(holders=holders)
        try:
            half = asyncio.run(
                module.sweep_local(
                    (ORG,),
                    request_id="sweep-p3",
                    claims_for=lambda org, claims=claims: claims,
                    port_for=lambda org, claims=claims: t9.LocalPort(claims.holders),
                    store_for=lambda org, w=w: w.store,
                    alerts=Alerts(),
                    termination_alerts=w.termination_alerts,
                    sleep=t9._no_sleep,
                    **kw,
                )
            )
            check_value = half.to_dict()["gpu_processes"]["check"]
        except Exception as exc:  # noqa: BLE001
            check_value = f"raised {type(exc).__name__}"
        pin(
            f"G10b {why}",
            f"{why} given: the check does not run ({check_value})",
            check_value == "not_run",
        )
    result, alerts = local((ORG,), module)
    pin(
        "G10",
        "no probe given: not_run, nothing alerted",
        result.to_dict()["gpu_processes"] == {"check": "not_run", "unattributed_devices": 0}
        and codes(alerts) == [],
    )
    pin(
        "G11",
        "the alert code is a closed code of the sweeper and of the telemetry kind",
        "unattributed_gpu_process" in module.ALERT_CODES,
    )
    # FTF-R008-P2c-QW: a placement with no host process view says so, distinct from "no GPU".
    result, alerts = local(
        (ORG,),
        module,
        gpu=raising(module.HostProcessViewUnavailable()),
        devices=lambda org: frozenset(),
    )
    out = result.to_dict()
    pin(
        "G12",
        f"no host process view: its own reason, not BLOCKED_EXTERNAL, nothing alerted ({out})",
        out["gpu_processes"]
        == {"check": "host_process_view_unavailable", "unattributed_devices": 0}
        and out["status"] == "SWEPT"
        and not result.gpu_blocked
        and codes(alerts) == []
        and module.HOST_PROCESS_VIEW_UNAVAILABLE != module.GPU_NOT_PRESENT,
    )
    return flags


# --- L: the liveness rule ------------------------------------------------------------------------


def section_l(module: Any = sw) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is REAL_SW:
            check(tag, description, condition)

    now = 1_000_000.0
    ok = module.liveness_healthy

    def text(**kv: Any) -> str:
        return json.dumps(kv)

    pin(
        "L1", "a fresh SWEPT pass is healthy", ok(text(at=now - 5, status="SWEPT"), now, 60) is True
    )
    pin(
        "L2",
        "exactly three intervals old is healthy",
        ok(text(at=now - 180, status="SWEPT"), now, 60) is True,
    )
    pin(
        "L3",
        "older than three intervals is unhealthy",
        ok(text(at=now - 180.5, status="SWEPT"), now, 60) is False,
    )
    pin(
        "L3b",
        "the bound scales with --every",
        ok(text(at=now - 31, status="SWEPT"), now, 10) is False,
    )
    pin("L4", "a BLOCKED pass is unhealthy", ok(text(at=now, status="BLOCKED"), now, 60) is False)
    pin(
        "L5",
        "a time in the future is unhealthy",
        ok(text(at=now + 1, status="SWEPT"), now, 60) is False,
    )
    for why, raw in (
        ("not JSON", "x"),
        ("not an object", "[]"),
        ("an extra key", text(at=now, status="SWEPT", org=ORG)),
        ("a missing key", text(at=now)),
        ("a boolean time", text(at=True, status="SWEPT")),
        ("a string time", text(at=str(now), status="SWEPT")),
    ):
        pin(f"L6 {why}", f"{why}: unhealthy", ok(raw, now, 60) is False)
    return flags


# --- P: the GPU-process probe --------------------------------------------------------------------


class Host:
    def __init__(self, result: CommandResult) -> None:
        self.result = result
        self.calls: list[tuple] = []

    def run(self, argv: Any, timeout: float) -> CommandResult:
        self.calls.append((tuple(argv), timeout))
        return self.result


def section_p(module: Any = worker) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is REAL_WORKER:
            check(tag, description, condition)

    def probe(result: CommandResult) -> Any:
        host = Host(result)
        try:
            return module._gpu_compute_devices(host), host
        except Exception as exc:  # noqa: BLE001
            return exc, host

    got, host = probe(CommandResult(0, f"  {GPU_A}, 4242  \n{GPU_B}, 17\n\n{GPU_A},99\t\n", ""))
    pin(
        "P1",
        f"the devices of the host's compute processes, de-duplicated ({got})",
        got == frozenset({GPU_A, GPU_B})
        and host.calls
        == [(("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"), 30)],
    )
    got, _ = probe(CommandResult(0, "", ""))
    pin("P2", "no compute process: the empty set", got == frozenset())
    got, _ = probe(CommandResult(None, "", "nvidia-smi not found on PATH"))
    pin("P3", "no nvidia-smi: GpuProcessesAbsent", isinstance(got, sw.GpuProcessesAbsent))
    for why, result in (
        ("a non-zero exit", CommandResult(9, "", "NVML: driver not loaded")),
        ("a timeout", CommandResult(None, "", "", timed_out=True)),
        ("a malformed line", CommandResult(0, f"{GPU_A}, 1\n1234, /usr/bin/python, x\n", "")),
        ("a line with no pid", CommandResult(0, f"{GPU_A}\n", "")),
        ("a pid instead of a device", CommandResult(0, "4242, 17\n", "")),
    ):
        got, _ = probe(result)
        pin(
            f"P4 {why}",
            f"{why}: unreadable (raised, never an empty list) ({got!r})",
            isinstance(got, Exception) and not isinstance(got, sw.GpuProcessesAbsent),
        )
    return flags


# --- W: the CLI's liveness file and pass deadline --------------------------------------------------


def run_sweep(environ: dict[str, str], *argv: str, module: Any = worker) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = module.main(["device-lease", "sweep", *argv], env=environ)
    return rc, out.getvalue(), err.getvalue()


class Stores:
    """The CLI's stores swapped for doubles (no database): claims, leases, records."""

    def __init__(self, module: Any, active: Any = frozenset()) -> None:
        self.module = module
        self.saved = {
            n: getattr(module, n)
            for n in ("UNBEATEN_CLAIMS", "LEASE_STORE", "RECONCILIATION_STORE", "SWEEP_SLEEP")
        }
        self.active = active
        self.built: list[str] = []

    def __enter__(self) -> Stores:
        holders: dict[str, Any] = {}
        w = t9.world()

        def lease_store(environ: Any, org: Any) -> Any:
            self.built.append(str(org))
            store = types.SimpleNamespace(
                acquire=None,
                get=None,
                release=None,
                active_device_uuids=lambda: (
                    self.active[str(org)] if isinstance(self.active, dict) else self.active
                ),
            )
            return store

        async def no_sleep(_seconds: float) -> None:
            return None

        self.module.UNBEATEN_CLAIMS = lambda environ, org: t9.Claims(holders=holders)
        self.module.LEASE_STORE = lease_store
        self.module.RECONCILIATION_STORE = lambda environ, org, scope: w.store
        self.module.SWEEP_SLEEP = no_sleep
        return self

    def __exit__(self, *exc: Any) -> None:
        for n, v in self.saved.items():
            setattr(self.module, n, v)


def section_w(module: Any = worker) -> list[bool]:
    flags: list[bool] = []

    def pin(tag: str, description: str, condition: bool) -> None:
        flags.append(condition)
        if module is REAL_WORKER:
            check(tag, description, condition)

    alarms: list[int] = []
    real_alarm = module.signal.alarm

    def record_alarm(seconds: int) -> int:
        alarms.append(seconds)
        return 0

    module.signal.alarm = record_alarm
    try:
        with tempfile.TemporaryDirectory() as tmp, Stores(module):
            path = os.path.join(tmp, "liveness.json")
            env = {"SOVRA_SWEEP_LIVENESS_FILE": path, "PATH": ""}
            before = time.time()
            rc, out, _err = run_sweep(
                env, "--organization-id", ORG, "--passes", "2", "--every", "10", module=module
            )
            raw = Path(path).read_text(encoding="utf-8") if os.path.exists(path) else ""
            data = json.loads(raw) if raw else {}
            leftovers = sorted(os.listdir(tmp))
            lines = [json.loads(x) for x in out.splitlines() if x.startswith("{")]
            pin(
                "W1",
                f"each pass writes the liveness file: time and status only ({raw!r}, {leftovers})",
                rc == 0
                and set(data) == {"at", "status"}
                and data["status"] == "SWEPT"
                and before <= data["at"] <= time.time() + 1
                and ORG not in raw
                and leftovers == ["liveness.json"],
            )
            pin(
                "W2",
                f"each pass is bounded by SIGALRM at 5 x --every, cleared after it ({alarms})",
                alarms == [50, 0, 50, 0],
            )
            pin(
                "W3",
                "in this sandbox (no nvidia-smi on PATH) each pass says BLOCKED_EXTERNAL and is SWEPT",
                [x.get("gpu_processes", {}).get("check") for x in lines[:2]]
                == ["BLOCKED_EXTERNAL", "BLOCKED_EXTERNAL"]
                and lines[-1]["status"] == "SWEEP_RUN"
                and lines[-1]["passes"] == 2,
            )
            alarms.clear()
            rc, out, _err = run_sweep(env, "--passes", "1", "--every", "10", module=module)
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            pin(
                "W4",
                f"no organization configured: the liveness file says BLOCKED, exit 3 ({data})",
                rc == 3 and data["status"] == "BLOCKED",
            )
            alarms.clear()
            rc, _out, _err = run_sweep(
                {"PATH": ""},
                "--organization-id",
                ORG,
                "--passes",
                "1",
                "--every",
                "10",
                module=module,
            )
            pin(
                "W5",
                "without a liveness file: no alarm is set (a one-off run)",
                alarms == [] and rc == 0,
            )
            alarms.clear()
            env_bad = {"SOVRA_SWEEP_LIVENESS_FILE": os.path.join(tmp, "missing", "x.json")}
            rc, _out, err = run_sweep(
                env_bad, "--organization-id", ORG, "--passes", "1", "--every", "10", module=module
            )
            pin(
                "W6",
                f"an unwritable liveness file: exit 3, BLOCKED liveness_unwritable ({err[-200:]!r})",
                rc == 3 and "liveness_unwritable" in err,
            )
        with Stores(module, active=frozenset({GPU_A})) as stores:
            gpu = Host(CommandResult(0, f"{GPU_A}, 101\n{GPU_C}, 102\n", ""))
            real_host = module.RealHostAccess
            module.RealHostAccess = lambda: gpu
            try:
                rc, out, err = run_sweep(
                    {}, "--organization-id", ORG, "--passes", "1", "--every", "10", module=module
                )
            finally:
                module.RealHostAccess = real_host
            events = [json.loads(x) for x in err.splitlines() if x.startswith("{")]
            alerts_seen = [e for e in events if e.get("event") == "sweeper_alert"]
            pin(
                "B1",
                f"the live caller wires the host probe and the tenant's lease store ({alerts_seen})",
                [(a.get("code"), a.get("device_uuid")) for a in alerts_seen]
                == [("unattributed_gpu_process", GPU_C)]
                and ORG in stores.built
                and rc == 3,
            )
        # Two organizations, each holding its own device: each is read with its own store, so
        # only the truly unleased device is alerted (never the second organization's).
        with Stores(module, active={ORG: frozenset({GPU_A}), ORG_B: frozenset({GPU_B})}) as stores:
            gpu = Host(CommandResult(0, f"{GPU_A}, 101\n{GPU_B}, 102\n{GPU_C}, 103\n", ""))
            real_host = module.RealHostAccess
            module.RealHostAccess = lambda: gpu
            try:
                rc, out, err = run_sweep(
                    {},
                    "--organization-id",
                    ORG,
                    "--organization-id",
                    ORG_B,
                    "--passes",
                    "1",
                    "--every",
                    "10",
                    module=module,
                )
            finally:
                module.RealHostAccess = real_host
            events = [json.loads(x) for x in err.splitlines() if x.startswith("{")]
            alerts_seen = [e for e in events if e.get("event") == "sweeper_alert"]
            pin(
                "B1b",
                f"two organizations: each organization's devices read with its own store, only the "
                f"device leased by neither is alerted ({alerts_seen})",
                [(a.get("code"), a.get("device_uuid")) for a in alerts_seen]
                == [("unattributed_gpu_process", GPU_C)]
                and {ORG, ORG_B} <= set(stores.built),
            )
        # The liveness file is replaced atomically: written to a temporary name beside it, then
        # renamed over it (a reader never sees half a file).
        replaced: list[tuple[str, str]] = []
        real_replace = module.os.replace

        def record_replace(src: Any, dst: Any) -> None:
            replaced.append((str(src), str(dst)))
            real_replace(src, dst)

        module.os.replace = record_replace
        try:
            with tempfile.TemporaryDirectory() as tmp, Stores(module):
                path = os.path.join(tmp, "liveness.json")
                run_sweep(
                    {"SOVRA_SWEEP_LIVENESS_FILE": path, "PATH": ""},
                    "--organization-id",
                    ORG,
                    "--passes",
                    "1",
                    "--every",
                    "10",
                    module=module,
                )
        finally:
            module.os.replace = real_replace
        pin(
            "W1b",
            f"the liveness file is renamed into place from a temporary sibling ({replaced})",
            len(replaced) == 1
            and replaced[0][1] == path
            and os.path.dirname(replaced[0][0]) == os.path.dirname(path)
            and replaced[0][0] != path,
        )
    finally:
        module.signal.alarm = real_alarm
    for every, ok in (("9.99", False), ("10", True), ("3600", True), ("3600.01", False)):
        with Stores(module):
            rc, _out, err = run_sweep(
                {"PATH": ""},
                "--organization-id",
                ORG,
                "--passes",
                "1",
                "--every",
                every,
                module=module,
            )
        pin(
            f"B2 {every}",
            f"--every {every}: {'accepted' if ok else 'a usage error'}",
            (rc != 2) if ok else (rc == 2 and "--every must be 10-3600" in err),
        )
    # FTF-R008-P2c-QW: the placement's declaration of no host process view reaches the check, and
    # only `unavailable` (or nothing) is accepted.
    for view, want in (
        ("unavailable", "host_process_view_unavailable"),
        ("", "BLOCKED_EXTERNAL"),
    ):
        with Stores(module):
            env = {"PATH": "", **({"SOVRA_SWEEP_GPU_PROCESS_VIEW": view} if view else {})}
            rc, out, _err = run_sweep(
                env, "--organization-id", ORG, "--passes", "1", "--every", "10", module=module
            )
        pin(
            f"V1 {view or 'unset'}",
            f"process view {view or 'unset'}: the GPU check answers {want} ({out[-300:]})",
            rc != 2 and f'"check": "{want}"' in out,
        )
    with Stores(module):
        rc, _out, err = run_sweep(
            {"PATH": "", "SOVRA_SWEEP_GPU_PROCESS_VIEW": "host"},
            "--organization-id",
            ORG,
            "--passes",
            "1",
            "--every",
            "10",
            module=module,
        )
    pin(
        "V2",
        "any other process-view value is a usage error",
        rc == 2 and "SOVRA_SWEEP_GPU_PROCESS_VIEW must be unset or unavailable" in err,
    )
    return flags


# --- I: the deployment -------------------------------------------------------------------------------


def section_i() -> None:
    compose = yaml.safe_load((ROOT / "infra/internal/compose.yaml").read_text(encoding="utf-8"))
    services = compose["services"]
    svc = services.get("orphan-sweeper", {})
    env = svc.get("environment", {})
    check(
        "I1",
        "the service runs the sweeper role as sovra_worker (FTF-R008-P3c), with its own secret only",
        env.get("SOVRA_FACTORY_ROLE") == "sweeper"
        and env.get("SOVRA_DATABASE_URL")
        == "postgresql+psycopg://sovra_worker@postgres:5432/factory"
        and svc.get("secrets") == ["sovra_db_sovra_worker"]
        and svc.get("user") == "10001:10001"
        and svc.get("networks") == ["data"],
    )
    tmpfs = svc.get("tmpfs") or [""]
    check(
        "I2",
        "the liveness file lives on the service's own tmpfs (owned by the service user)",
        env.get("SOVRA_SWEEP_LIVENESS_FILE") == "/run/sovra-sweeper/liveness.json"
        and tmpfs == ["/run/sovra-sweeper:size=64k,mode=0700,uid=10001,gid=10001"],
    )
    check(
        "I3",
        "organizations and the interval come from the operator env (default 60 s, none = BLOCKED)",
        env.get("SOVRA_SWEEP_ORGANIZATIONS") == "${SOVRA_SWEEP_ORGANIZATIONS:-}"
        and env.get("SOVRA_SWEEP_EVERY_SECONDS") == "${SOVRA_SWEEP_EVERY_SECONDS:-60}",
    )
    health = svc.get("healthcheck") or {}
    check(
        "I4",
        "the healthcheck runs the health script; restart unless-stopped; no profile (always up)",
        health.get("test")
        == ["CMD", "python", "/srv/sovra/infra/internal/factory/sweeper_health.py"]
        and svc.get("restart") == "unless-stopped"
        and "profiles" not in svc
        and svc.get("depends_on")
        == {"factory-migrate": {"condition": "service_completed_successfully"}},
    )
    dependents = [
        name
        for name, other in services.items()
        if "orphan-sweeper" in (other.get("depends_on") or {})
    ]
    check("I5", f"nothing depends on the sweeper ({dependents})", dependents == [])
    run_sh = (ROOT / "infra/internal/factory/run.sh").read_text(encoding="utf-8")
    sweeper_sh = (ROOT / "infra/internal/factory/sweeper.sh").read_text(encoding="utf-8")
    check(
        "I6",
        "run.sh dispatches the sweeper role; sweeper.sh reads only sovra_worker's secret and execs the "
        "long-lived local sweep",
        'sweeper) exec /bin/sh "$here/sweeper.sh" ;;' in run_sh
        and sweeper_sh.count("/run/secrets/") == 1
        and "PGPASSWORD=$(secret sovra_db_sovra_worker)\n" in sweeper_sh
        and "exec python -m workers.training device-lease sweep --passes 100000" in sweeper_sh
        and '--every "${SOVRA_SWEEP_EVERY_SECONDS:-60}"' in sweeper_sh
        and 100000 <= sw.MAX_PASSES,
    )
    dockerfile = (ROOT / "infra/internal/factory/Dockerfile").read_text(encoding="utf-8")
    ignore = (ROOT / "infra/internal/factory/Dockerfile.dockerignore").read_text(encoding="utf-8")
    check(
        "I7",
        "the image carries sweeper.sh and the health script",
        "infra/internal/factory/sweeper.sh" in dockerfile
        and "infra/internal/factory/sweeper_health.py" in dockerfile
        and "!infra/internal/factory/sweeper.sh" in ignore
        and "!infra/internal/factory/sweeper_health.py" in ignore,
    )
    script = ROOT / "infra/internal/factory/sweeper_health.py"
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "l.json")

        def run_health(content: str | None, every: str = "60") -> int:
            if content is None:
                if os.path.exists(path):
                    os.unlink(path)
            else:
                Path(path).write_text(content, encoding="utf-8")
            env = {
                **os.environ,
                "PYTHONPATH": f"{ROOT}:{ROOT / 'apps' / 'api'}",
                "SOVRA_SWEEP_LIVENESS_FILE": path,
                "SOVRA_SWEEP_EVERY_SECONDS": every,
            }
            return subprocess.run(
                [sys.executable, str(script)], env=env, capture_output=True, check=False
            ).returncode

        now = time.time()
        check(
            "I8",
            "the health script: fresh SWEPT 0; BLOCKED, stale, missing or bad interval 1",
            run_health(json.dumps({"at": now, "status": "SWEPT"})) == 0
            and run_health(json.dumps({"at": now, "status": "BLOCKED"})) == 1
            and run_health(json.dumps({"at": now - 200, "status": "SWEPT"})) == 1
            and run_health(json.dumps({"at": now - 40, "status": "SWEPT"}), every="10") == 1
            and run_health(None) == 1
            and run_health(json.dumps({"at": now, "status": "SWEPT"}), every="x") == 1,
        )


# --- S: the active-lease read (the store, on SQLite) and its binding -----------------------------


def section_s() -> None:
    import contextlib
    import uuid as uuidlib
    from datetime import UTC, datetime

    import workers.training.device_lease_binding as dlb
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool
    from sqlalchemy.schema import CreateTable

    import app.compute.device_lease_store as dls
    from app.db.tenant_context import TenantContext

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    ddl = str(CreateTable(cast(Any, dls.ComputeDeviceLease.__table__)).compile(engine))
    with engine.begin() as conn:
        conn.execute(text(ddl.replace(" UUID", " TEXT")))
    org_a, org_b = uuidlib.UUID(ORG), uuidlib.UUID(ORG_B)
    rows = [
        (org_a, "local_nvidia", GPU_B, "active", 7),
        (org_a, "local_nvidia", GPU_A, "active", 3),
        (org_a, "local_nvidia", GPU_C, "released", 1),
        (org_a, "byoc_kubernetes", None, "active", 2),
        (org_b, "local_nvidia", "GPU-0b0b0b0b-0000-4000-8000-000000000000", "active", 4),
    ]
    with Session(engine) as session:
        for org, provider, device, state, epoch in rows:
            session.add(
                dls.ComputeDeviceLease(
                    id=uuidlib.uuid4(),
                    organization_id=org,
                    provider=provider,
                    device_uuid=device,
                    holder_ref=f"h-{epoch}",
                    fencing_epoch=epoch,
                    state=state,
                    acquired_at=datetime.now(UTC),
                    created_by="test",
                )
            )
        session.commit()
    seen: list[Any] = []
    real_exec = dls.execute_tenant_scoped

    def exec_scoped(session: Any, org: Any, statement: Any, params: Any = None) -> Any:
        seen.append((org, statement))
        return session.execute(statement)

    setattr(dls, "execute_tenant_scoped", exec_scoped)  # noqa: B010
    try:
        with Session(engine) as session:
            got = dls.list_active_device_leases(session, TenantContext(organization_id=org_a))
    finally:
        dls.execute_tenant_scoped = real_exec
    sql = str(seen[0][1].compile(compile_kwargs={"literal_binds": True})) if seen else ""
    check(
        "S1",
        f"the store lists this organization's active local leases, oldest epoch first ({[r.device_uuid for r in got]})",
        isinstance(got, list)
        and [r.device_uuid for r in got] == [GPU_A, GPU_B]
        and seen[0][0] == org_a
        and f"LIMIT {dls.MAX_LISTED_JOB_LEASES + 1}" in sql,
    )

    class Row:
        def __init__(self, device: Any) -> None:
            self.device_uuid = device

    def binding(listed: list[Any]) -> Any:
        real_session, real_list = dlb.tenant_scoped_session_for, dlb.list_active_device_leases

        @contextlib.contextmanager
        def scoped(factory: Any, context: Any) -> Any:
            yield object()

        setattr(dlb, "tenant_scoped_session_for", scoped)  # noqa: B010
        dlb.list_active_device_leases = lambda session, context: listed
        try:
            return dlb.SqlLeaseStore(
                cast(Any, lambda: None), org_a, request_id="r"
            ).active_device_uuids()
        except Exception as exc:  # noqa: BLE001
            return exc
        finally:
            dlb.tenant_scoped_session_for, dlb.list_active_device_leases = real_session, real_list

    got_b = binding([Row(GPU_A), Row(None), Row(GPU_B), Row(GPU_A)])
    check(
        "S2",
        f"the binding answers the devices as a frozenset, none skipped ({got_b})",
        got_b == frozenset({GPU_A, GPU_B}),
    )
    bound = dls.MAX_LISTED_JOB_LEASES
    check(
        "S3",
        "exactly the store's bound is read",
        binding([Row(GPU_A)] * bound) == frozenset({GPU_A}),
    )
    over = binding([Row(GPU_A)] * (bound + 1))
    check(
        "S4",
        f"a list cut at the bound is refused, never read as complete ({over!r})",
        isinstance(over, ValueError),
    )


# --- M: each pin RED on its mutant ---------------------------------------------------------------


def _mutant(path: str, name: str, old: str, new: str) -> Any:
    source = (ROOT / path).read_text(encoding="utf-8")
    assert source.count(old) == 1, old
    spec = importlib.util.spec_from_loader(name, loader=None)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    exec(compile(source.replace(old, new), name, "exec"), mod.__dict__)
    return mod


def section_m() -> None:
    sweeper_path = "workers/training/orphan_resource_sweeper.py"
    for tag, old, new in (
        (
            "M1 leased devices not subtracted",
            "    unattributed = sorted(running - leased)\n",
            "    unattributed = sorted(running)\n",
        ),
        (
            "M2 only the first organization's leases",
            "        leased |= held\n",
            "        leased = set(held)\n",
        ),
        (
            "M3 absent treated as unreadable",
            "    except GpuProcessesAbsent:\n        return GPU_NOT_PRESENT, 0, False\n",
            "",
        ),
        (
            "M4 an unreadable list read as empty",
            '        await alert("inventory_unreadable")\n        return "inventory_unreadable", 0, True\n    if not isinstance(running',
            '        return "checked", 0, False\n    if not isinstance(running',
        ),
        (
            "M5 the GPU check never BLOCKED",
            '        return "inventory_unreadable", 0, True\n    leased',
            '        return "inventory_unreadable", 0, False\n    leased',
        ),
        (
            "M6 the device not in the alert",
            '        await alert("unattributed_gpu_process", device)\n',
            '        await alert("unattributed_gpu_process")\n',
        ),
        (
            "M7 the liveness bound widened",
            "LIVENESS_STALE_FACTOR: Final = 3\n",
            "LIVENESS_STALE_FACTOR: Final = 30\n",
        ),
        (
            "M8 a BLOCKED pass healthy",
            '    if (status,) == (SWEPT,):\n        return "healthy"\n',
            '    if True:\n        return "healthy"\n',
        ),
        (
            "M9 extra keys accepted",
            'if not isinstance(data, dict) or set(data) != {"at", "status"}:',
            'if not isinstance(data, dict) or not {"at", "status"} <= set(data):',
        ),
        (
            "M21 no host process view read as an unreadable inventory",
            "    except HostProcessViewUnavailable:\n        return HOST_PROCESS_VIEW_UNAVAILABLE, 0, False\n",
            "",
        ),
        (
            "M10 a lease store fault attributes",
            '            await alert("lease_store_unavailable")\n            return "lease_store_unavailable", 0, True\n        if not isinstance(held',
            "            held = frozenset()\n        if not isinstance(held",
        ),
    ):
        mutant = _mutant(sweeper_path, "sweeper_mutant_p3", old, new)
        try:
            flags = section_g(mutant) + section_l(mutant)
        except Exception:  # noqa: BLE001 -- a mutant that crashes is red
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))
    main_path = "workers/training/__main__.py"
    for tag, old, new in (
        (
            "M11 no alarm",
            "                signal.alarm(int(every * PASS_DEADLINE_FACTOR))\n",
            "                pass\n",
        ),
        (
            "M12 the alarm never cleared",
            "            if liveness:\n                signal.alarm(0)\n",
            "",
        ),
        (
            "M13 no liveness written",
            "                _write_liveness(liveness, result.health, time.time())\n",
            "                pass\n",
        ),
        (
            "M14 a missing nvidia-smi read as unreadable",
            "    if done.returncode is None and not done.timed_out:\n        raise sweeper.GpuProcessesAbsent()\n",
            "",
        ),
        (
            "M15 a timeout read as absent",
            "    if done.returncode is None and not done.timed_out:",
            "    if done.returncode is None:",
        ),
        (
            "M16 malformed lines accepted",
            "    if devices is None or not all(sweeper.GPU_UUID.fullmatch(d) for d in devices):\n",
            "    if devices is None:\n",
        ),
        (
            "M17 the probe not wired",
            "                    else lambda: _gpu_compute_devices(probe_host)\n",
            "                    else None\n",
        ),
        (
            "M22 the placement's process view ignored",
            '                    if process_view == "unavailable"\n',
            "                    if False\n",
        ),
        (
            "M23 any process-view value accepted",
            '        if process_view not in ("", "unavailable"):\n',
            "        if False:\n",
        ),
        (
            "M19 every organization's devices read from the first organization's store",
            "        store = LEASE_STORE(environ, _canonical_uuid(org))\n        return cast(Any, store)",
            "        store = LEASE_STORE(environ, _canonical_uuid(organizations[0]))\n        return cast(Any, store)",
        ),
        (
            "M20 the liveness file written in place",
            "    tmp.write_text(",
            "    tmp = target\n    tmp.write_text(",
        ),
        (
            "M18 an unwritable liveness file ignored",
            "    except OSError:\n        # The liveness file cannot be written",
            "    except ZeroDivisionError:\n        # The liveness file cannot be written",
        ),
    ):
        mutant = _mutant(main_path, "worker_mutant_p3", old, new)
        try:
            flags = section_p(mutant) + section_w(mutant)
        except Exception:  # noqa: BLE001
            flags = [False]
        check(tag, f"{tag}: some pinned outcome turns RED", not all(flags))


def main() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        section_g()
        section_l()
        section_p()
        section_w()
        section_i()
        section_s()
        section_m()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{CID}: {len(FAILURES)} of {CHECKS[0]} checks failed")
        raise SystemExit(1)
    print(f"{CID}: {CHECKS[0]}/{CHECKS[0]} checks pass")


if __name__ == "__main__":
    main()
