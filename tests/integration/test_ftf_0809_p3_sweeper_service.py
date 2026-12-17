#!/usr/bin/env python3
"""FTF-0809-P3 live proof: the orphan sweeper as a deployed, independent, periodic process
(Section 70.3), in the internal compact placement (infra/internal/compose.yaml `orphan-sweeper`).

Nobody runs a CLI. The stack is the real Postgres, the real migration job and the real sweeper
service built from the Factory image, every secret generated in this run. Each case seeds, as the
cluster's superuser over the container's own socket, an organization and a local device lease that
NEVER beat and was acquired an hour ago (past any first-beat window).

- R (RED): SOVRA_SWEEP_ORGANIZATIONS unset -> every pass BLOCKED (`organizations_not_configured`),
  the container reports unhealthy, and the lease is left exactly as it was.
- U (FTF-0802-F1, unverifiable): this placement has no NVIDIA tool, so with nobody invoking
  anything a never-beaten lease is claimed but never released: RECONCILIATION_REQUIRED with the
  charge open, a reconciliation_alert naming the reason (`termination_blocked`); the pass line says
  SWEPT with health ATTENTION and needs_attention, and the service turns unhealthy with its health
  check printing `sweeper attention` (unresolved work, not a broken sweeper: FTF-0809-P3-F1). A
  local lease is released only once this host's nvidia-smi lists its device free.
- C (configured, --every 10, nothing to sweep): the container is healthy;
  the liveness file holds the time and status only (tmpfs); the pass reports the GPU-process check
  BLOCKED_EXTERNAL (no NVIDIA tool in this placement) and SWEPT.
- F (frozen): the process stopped with SIGSTOP from outside -> unhealthy within three intervals
  plus the healthcheck's window (a frozen sweeper is visible, not restarted).

Run as CI does, after tests/integration/test_internal_placement.py in the same job (it reuses that
job's Factory image when present):
`uv run python3 tests/integration/test_ftf_0809_p3_sweeper_service.py`.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


pl = _load("placement_for_0809p3", "tests/integration/test_internal_placement.py")

CID = "FTF-0809-P3"
PROJECT = "sovra-p3sweep"
EVERY = 10
SERVICES = ("postgres", "factory-migrate", "orphan-sweeper")
FAILURES: list[str] = []


def check(tag: str, label: str, ok: object, detail: object = "") -> None:
    print(
        f"[{'PASS' if ok else 'FAIL'}] {tag}: {label}" + ("" if ok else f" -- {detail}"), flush=True
    )
    if not ok:
        FAILURES.append(f"{tag}: {label}")


def sh(args: list[str], env: dict[str, str] | None = None, timeout: int = 900) -> Any:
    return subprocess.run(
        args, capture_output=True, text=True, env=env, timeout=timeout, check=False
    )


def compose(env: dict[str, str], *args: str, timeout: int = 900) -> Any:
    return sh(
        ["docker", "compose", "-p", PROJECT, "-f", str(pl.COMPOSE), *args], env=env, timeout=timeout
    )


def container(env: dict[str, str], service: str) -> str:
    return compose(env, "ps", "-a", "-q", service).stdout.strip()


def health(cid: str) -> str:
    out = sh(["docker", "inspect", "-f", "{{.State.Health.Status}}", cid])
    return out.stdout.strip()


def health_output(cid: str) -> str:
    """The last healthcheck's printed reason (`sweeper <reason>`, FTF-0809-P3-F1)."""
    out = sh(["docker", "inspect", "-f", "{{json .State.Health.Log}}", cid]).stdout
    try:
        log = json.loads(out) or []
    except ValueError:
        return ""
    return str(log[-1].get("Output", "")).strip() if log else ""


def psql(env: dict[str, str], sql: str) -> str:
    out = compose(
        env,
        "exec",
        "-T",
        "-u",
        "postgres",
        "postgres",
        "psql",
        "-d",
        "factory",
        "-v",
        "ON_ERROR_STOP=1",
        "-Atc",
        sql,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr[-600:])
    return out.stdout.strip()


def image() -> None:
    """The Factory image, tagged for this project's two Factory services."""
    have = sh(["docker", "image", "inspect", "sovra-internal-factory-api"]).returncode == 0
    if not have:
        print("+ docker build factory", flush=True)
        build_args = []
        ca = os.environ.get("SOVRA_BUILD_CA")
        if ca:
            build_args = ["--secret", f"id=build_ca,src={ca}"]
        built = sh(
            [
                "docker",
                "build",
                "-q",
                *build_args,
                "-f",
                str(ROOT / "infra/internal/factory/Dockerfile"),
                "-t",
                "sovra-internal-factory-api",
                str(ROOT),
            ],
            timeout=2400,
        )
        if built.returncode != 0:
            raise RuntimeError(built.stderr[-2000:])
    for service in ("factory-migrate", "orphan-sweeper"):
        sh(["docker", "tag", "sovra-internal-factory-api", f"{PROJECT}-{service}"])


def start(env: dict[str, str]) -> None:
    compose(env, "down", "-v", "--remove-orphans", timeout=600)
    up = compose(env, "up", "-d", "--no-build", *SERVICES)
    if up.returncode != 0:
        raise RuntimeError(up.stderr[-2000:])
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        cid = container(env, "factory-migrate")
        state = sh(["docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", cid])
        if state.stdout.strip() == "exited 0":
            return
        if state.stdout.strip().startswith("exited"):
            raise RuntimeError(
                "factory-migrate failed: " + compose(env, "logs", "factory-migrate").stdout[-2000:]
            )
        time.sleep(3)
    raise RuntimeError("factory-migrate did not finish")


def seed(env: dict[str, str], org: str) -> str:
    """An organization and one never-beaten local lease, acquired an hour ago (superuser, past
    the one-way triggers: the clock moved)."""
    lease = str(uuid.uuid4())
    suffix = org[-12:]
    psql(
        env,
        "INSERT INTO organizations (id, name, slug) VALUES "
        f"('{org}', 'P3 {suffix}', 'p3-{suffix}') ON CONFLICT (id) DO NOTHING",
    )
    psql(
        env,
        "SET session_replication_role = replica; "
        "INSERT INTO compute_device_leases (id, organization_id, provider, device_uuid, "
        "device_index, device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, "
        "state, acquired_at, created_by) VALUES "
        f"('{lease}', '{org}', 'local_nvidia', 'GPU-00000000-0809-4003-8000-{suffix}', 0, "
        "'SIMULATED GPU (FTF-0809-P3)', 85899345920, 'holder-p3', 1073741824, 'active', "
        "now() - interval '1 hour', 'ftf-0809-p3-test')",
    )
    return lease


def lease_state(env: dict[str, str], lease: str) -> str:
    return psql(env, f"SELECT state FROM compute_device_leases WHERE id = '{lease}'")


def record_state(env: dict[str, str], lease: str) -> str:
    return psql(
        env,
        f"SELECT coalesce(string_agg(state, ','), '') FROM compute_reconciliation_records "
        f"WHERE lease_id = '{lease}'",
    )


def wait_for(predicate: Any, seconds: float, step: float = 3) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def pass_lines(env: dict[str, str]) -> list[dict[str, Any]]:
    out = compose(env, "logs", "--no-log-prefix", "orphan-sweeper").stdout
    lines = []
    for line in out.splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        # A pass line (not a sweeper_alert or log event, which carry `event`).
        if isinstance(parsed, dict) and "gpu_processes" in parsed and "event" not in parsed:
            lines.append(parsed)
    return lines


def red_case(base: dict[str, str]) -> None:
    env = {**base, "SOVRA_SWEEP_ORGANIZATIONS": ""}
    start(env)
    org = str(uuid.uuid4())
    lease = seed(env, org)
    cid = container(env, "orphan-sweeper")
    # start_period 60 s, then two failed checks 15 s apart.
    unhealthy = wait_for(lambda: health(cid) == "unhealthy", 150)
    lines = pass_lines(env)
    check(
        "R1",
        "no organization configured: the sweeper reports unhealthy",
        unhealthy,
        health(cid),
    )
    check(
        "R2",
        "...every pass is BLOCKED with organizations_not_configured",
        bool(lines)
        and all(
            line.get("status") == "BLOCKED"
            and line.get("alerts") == ["organizations_not_configured"]
            for line in lines
        ),
        lines[-2:],
    )
    check(
        "R3",
        "...and the never-beaten lease is left exactly as it was (active, no record)",
        lease_state(env, lease) == "active" and record_state(env, lease) == "",
        (lease_state(env, lease), record_state(env, lease)),
    )
    # The new read as the sweeper's own role (sovra_worker, FTF-R008-P3c), inside the deployed
    # container (row-level security):
    # each organization sees only its own active lease's device (another organization's lease
    # exists and is never returned).
    probe = (
        "import os, sys, uuid; os.environ['PGPASSWORD'] = "
        "open('/run/secrets/sovra_db_sovra_worker').read(); "
        "from workers.training.device_lease_binding import SqlLeaseStore as S; "
        "print(sorted(S.from_environment(os.environ, uuid.UUID(sys.argv[1]), request_id='p3')"
        ".active_device_uuids()))"
    )
    other_org = str(uuid.uuid4())
    seed(env, other_org)  # another organization with its own active lease (row-level security)
    mine_run = sh(["docker", "exec", cid, "python", "-c", probe, org])
    mine = mine_run.stdout.strip()
    other = sh(["docker", "exec", cid, "python", "-c", probe, other_org]).stdout.strip()
    nobody = sh(["docker", "exec", cid, "python", "-c", probe, str(uuid.uuid4())]).stdout.strip()
    check(
        "R4",
        "as sovra_worker (FTF-R008-P3c): each organization reads only its own active lease's "
        "device; an unknown one reads nothing",
        mine == f"['GPU-00000000-0809-4003-8000-{org[-12:]}']"
        and other == f"['GPU-00000000-0809-4003-8000-{other_org[-12:]}']"
        and nobody == "[]",
        (mine, other, mine_run.stderr[-600:]),
    )


def event_lines(env: dict[str, str], event: str) -> list[dict[str, Any]]:
    out = compose(env, "logs", "--no-log-prefix", "orphan-sweeper").stdout
    found = []
    for line in out.splitlines():
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("event") == event:
            found.append(parsed)
    return found


def unverifiable_case(base: dict[str, str]) -> None:
    """FTF-0802-F1 (Control-plane ruling): this placement has no NVIDIA tool, so the local
    terminate cannot verify the seeded lease's device free on this host. With nobody invoking
    anything, the never-beaten lease is CLAIMED but never released: its record is
    RECONCILIATION_REQUIRED with the charge open, it alerts, and the pass says BLOCKED."""
    org = str(uuid.uuid4())
    env = {**base, "SOVRA_SWEEP_ORGANIZATIONS": org}
    start(env)
    lease = seed(env, org)
    seeded_at = time.monotonic()
    held = wait_for(lambda: record_state(env, lease) == "RECONCILIATION_REQUIRED", 2 * EVERY + 60)
    took = time.monotonic() - seeded_at
    check(
        "C1",
        f"with nobody invoking anything, the never-beaten lease is claimed ({took:.0f} s) but NOT "
        "released: its device cannot be verified free on a host without an NVIDIA tool",
        held and lease_state(env, lease) == "active",
        (lease_state(env, lease), record_state(env, lease)),
    )
    charge = psql(
        env,
        "SELECT pending_charges_open FROM compute_reconciliation_records "
        f"WHERE lease_id = '{lease}'",
    )
    alerts = [a for a in event_lines(env, "reconciliation_alert") if a.get("lease_id") == lease]
    check(
        "C2",
        "...its reconciliation record is RECONCILIATION_REQUIRED with the charge open; it alerts",
        charge == "t" and bool(alerts),
        (charge, alerts[-1:]),
    )
    lines = pass_lines(env)
    last = lines[-1] if lines else {}
    org_line = (last.get("organizations") or [{}])[0]
    # FTF-0809-P3-F1: the sweeper worked (SWEPT) and left unresolved work (health ATTENTION).
    check(
        "C2b",
        "...the pass line says SWEPT, health ATTENTION and needs_attention, with the "
        "organization's finding orphan_unresolved / termination_blocked and the termination "
        "RECONCILIATION_REQUIRED (GPU check BLOCKED_EXTERNAL)",
        last.get("status") == "SWEPT"
        and last.get("health") == "ATTENTION"
        and last.get("needs_attention") is True
        and {
            (f.get("classification"), f.get("code"), f.get("lease_id"))
            for f in org_line.get("findings", [])
        }
        == {("orphan_unresolved", "termination_blocked", lease)}
        and [t.get("status") for t in org_line.get("terminations", [])]
        == ["RECONCILIATION_REQUIRED"]
        and last.get("gpu_processes") == {"check": "BLOCKED_EXTERNAL", "unattributed_devices": 0},
        last,
    )
    cid = container(env, "orphan-sweeper")
    # FTF-0809-P3-F1: unresolved work turns the deployed sweeper unhealthy, and its health check
    # says why (`sweeper attention`, never `sweeper blocked`).
    unhealthy = wait_for(lambda: health(cid) == "unhealthy", 150)
    check(
        "C2c",
        "...and the container turns unhealthy, its health check printing `sweeper attention`",
        unhealthy and health_output(cid) == "sweeper attention",
        (health(cid), health_output(cid)),
    )
    reasons = {a.get("code") for a in alerts}
    broken = {
        a.get("code")
        for a in event_lines(env, "sweeper_alert")
        if a.get("code")
        in ("organizations_not_configured", "inventory_unreadable", "lease_store_unavailable")
    }
    check(
        "C2d",
        "...and names its reason on stderr: the lease's reconciliation_alert says "
        "termination_blocked (an unresolved orphan), with no sweeper-broken alert",
        reasons == {"termination_blocked"} and not broken,
        (reasons, broken),
    )


def configured_case(base: dict[str, str]) -> None:
    """A configured organization with nothing to sweep: the deployed service is healthy."""
    org = str(uuid.uuid4())
    env = {**base, "SOVRA_SWEEP_ORGANIZATIONS": org}
    start(env)
    psql(
        env,
        "INSERT INTO organizations (id, name, slug) VALUES "
        f"('{org}', 'P3 {org[-12:]}', 'p3-{org[-12:]}') ON CONFLICT (id) DO NOTHING",
    )
    lease = org  # this organization has no lease; the liveness file must not name it either
    cid = container(env, "orphan-sweeper")
    check(
        "C3",
        "the configured sweeper is healthy",
        wait_for(lambda: health(cid) == "healthy", 90),
        health(cid),
    )
    raw = sh(["docker", "exec", cid, "cat", "/run/sovra-sweeper/liveness.json"]).stdout
    try:
        liveness = json.loads(raw)
    except ValueError:
        liveness = None
    check(
        "C4",
        "the liveness file holds the time and status only (no organization, lease or device)",
        isinstance(liveness, dict)
        and set(liveness) == {"at", "status"}
        and liveness["status"] == "SWEPT"
        and org not in raw
        and lease not in raw,
        raw,
    )
    mounts = sh(["docker", "exec", cid, "sh", "-c", "grep ' /run/sovra-sweeper ' /proc/mounts"])
    check("C5", "...on a tmpfs", " tmpfs " in mounts.stdout, mounts.stdout)
    lines = pass_lines(env)
    check(
        "C6",
        "each pass reports the GPU-process check BLOCKED_EXTERNAL (no NVIDIA tool here) and SWEPT",
        bool(lines)
        and lines[-1].get("status") == "SWEPT"
        and lines[-1].get("gpu_processes")
        == {"check": "BLOCKED_EXTERNAL", "unattributed_devices": 0},
        lines[-1:] if lines else lines,
    )
    stopped = sh(["docker", "kill", "--signal", "STOP", cid])
    unhealthy = wait_for(lambda: health(cid) == "unhealthy", 3 * EVERY + 60)
    check(
        "F1",
        "a frozen sweeper (SIGSTOP from outside) reports unhealthy within three intervals plus the "
        "healthcheck window",
        stopped.returncode == 0 and unhealthy,
        health(cid),
    )
    sh(["docker", "kill", "--signal", "CONT", cid])


def main() -> int:
    secrets_env = {name: "Aa1-" + secrets.token_hex(16) for name in pl.SECRET_VARS}
    secrets_env["SOVRA_EVALUATION_SSE_C_KEY"] = base64.b64encode(secrets.token_bytes(32)).decode()
    secrets_env["SOVRA_ADAPTER_PACKAGE_SSE_C_KEY"] = base64.b64encode(
        secrets.token_bytes(32)
    ).decode()
    base = {
        **os.environ,
        **secrets_env,
        **pl.SETTINGS,
        "SOVRA_SWEEP_EVERY_SECONDS": str(EVERY),
    }
    try:
        image()
        red_case(base)
        unverifiable_case(base)
        configured_case(base)
    except Exception as exc:  # noqa: BLE001 -- reported, then the stack is removed
        check("SETUP", "the stack could be started and seeded", False, exc)
        print(compose(base, "logs", "--tail", "60").stdout[-6000:])
    finally:
        compose(base, "down", "-v", "--remove-orphans", timeout=600)
    if FAILURES:
        print(f"\n{CID} deployed sweeper: {len(FAILURES)} FAILED")
        for failure in FAILURES:
            print("  -", failure)
        return 1
    print(f"\n{CID} deployed sweeper: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
