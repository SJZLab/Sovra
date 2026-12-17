#!/usr/bin/env python3
"""FTF-0809-P3-F1 live proof: the deployed orphan sweeper releases, holds and re-drives on a host
whose GPU is SIMULATED (owner rule 2026-12-02, CLAUDE.md "GPU evidence until release").

The stack is the real Postgres, the real migration job and the real `orphan-sweeper` service of
infra/internal/compose.yaml, built from the Factory image, every secret generated in this run.
Nobody runs a CLI. The sweeper is the shipped service definition, started by this test with
`docker compose run` of `orphan-sweeper` (no compose file is added, written or edited: FTF-0803
is untouched); the only test-only parts are on that command line: a read-only `-v` of the
scripted nvidia-smi kept in tests/integration/ftf_0809_p3_f1_gpu_sim/, a `-v` of the directory
holding the listings this test writes, and `-e PATH` putting the simulated tool first. It
answers FTF-0802-F1's two queries (`--query-gpu=uuid` and the one compute-process query
`--query-compute-apps=gpu_uuid,pid`). Production code reads no simulated tool: the sweeper runs
the same `nvidia-smi` it runs on a real host, and the proof asserts (T1-T4) that the simulated
tool is in neither the shipped compose file, the image, nor any FTF-0803 or placement
enumeration, and that no test container is left after teardown. The real-host command is owed
in docs/certifications/gpu-owed.md.

Phase 1 (one configured organization, every device free):
- L1: a never-beaten lease whose device shows no compute process is released and its record
  CLEARED with nobody invoking anything.
- K1: a pass killed after the intent write (an active never-beaten lease with a TERMINATING
  record) -> a later pass releases the lease and CLEARs the record.
- K2: a pass killed after the release, before CLEARED (a released lease with a TERMINATING record,
  invisible to the claim list) -> a later pass re-drives it to CLEARED (`record_cleared`).
- The service is healthy; each pass reports the GPU-process check `checked`, SWEPT.
Phase 2 (a compute process appears):
- L2: a never-beaten lease whose device still shows a compute process is held: the lease stays
  active, its record is RECONCILIATION_REQUIRED with the charge open, and a reconciliation_alert
  names it.
- A device with a compute process and no lease is alerted `unattributed_gpu_process` by its UUID.
- No pid from the listing appears in any log line or the liveness file.
- The held lease is unresolved work: the service turns unhealthy, its health check prints
  `sweeper attention` and the liveness file says ATTENTION.
Phase 3 (the busy device frees, a process stays on an unleased device):
- The held lease is released and CLEARED, and the service is healthy again although the
  unattributed_gpu_process alert keeps being raised (information, not unresolved work).

Run as CI does, after tests/integration/test_ftf_0809_p3_sweeper_service.py in the same job (it
reuses that job's Factory image when present):
`uv run python3 tests/integration/test_ftf_0809_p3_f1_sweeper_service.py`.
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
import tempfile
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
SIM_DIR = ROOT / "tests" / "integration" / "ftf_0809_p3_f1_gpu_sim"
# TEST HARNESS ONLY (owner rule 2026-12-02): the simulated nvidia-smi is mounted read-only and
# put first on PATH by this test's `docker compose run` command line, never by a compose file.
SIM_PATH = (
    "/opt/sovra-gpu-sim:/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)
LISTINGS: list[Path] = []


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


pl = _load("placement_for_0809p3f1", "tests/integration/test_internal_placement.py")

CID = "FTF-0809-P3-F1"
PROJECT = "sovra-p3f1sweep"
EVERY = 10
SERVICES = ("postgres", "factory-migrate")
SWEEPER = f"{PROJECT}-sim-sweeper"
PIDS = ("424242", "515151")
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
        ["docker", "compose", "-p", PROJECT, "-f", str(pl.COMPOSE), *args],
        env=env,
        timeout=timeout,
    )


def container(env: dict[str, str], service: str) -> str:
    return compose(env, "ps", "-a", "-q", service).stdout.strip()


def health(cid: str) -> str:
    return sh(["docker", "inspect", "-f", "{{.State.Health.Status}}", cid]).stdout.strip()


def health_output(cid: str) -> str:
    """The last healthcheck's printed reason (`sweeper <reason>`)."""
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


FACTORY_IMAGE = os.environ.get("SOVRA_TEST_FACTORY_IMAGE", "sovra-internal-factory-api")


def image() -> None:
    """The Factory image (the job's, built from this head), tagged for this project's services."""
    if sh(["docker", "image", "inspect", FACTORY_IMAGE]).returncode != 0:
        print("+ docker build factory", flush=True)
        ca = os.environ.get("SOVRA_BUILD_CA")
        build_args = ["--secret", f"id=build_ca,src={ca}"] if ca else []
        built = sh(
            [
                "docker",
                "build",
                "-q",
                *build_args,
                "-f",
                str(ROOT / "infra/internal/factory/Dockerfile"),
                "-t",
                FACTORY_IMAGE,
                str(ROOT),
            ],
            timeout=2400,
        )
        if built.returncode != 0:
            raise RuntimeError(built.stderr[-2000:])
    for service in ("factory-migrate", "orphan-sweeper"):
        sh(["docker", "tag", FACTORY_IMAGE, f"{PROJECT}-{service}"])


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


def start_sweeper(env: dict[str, str]) -> None:
    """The shipped `orphan-sweeper` service, run detached with the simulated tool added on the
    command line only."""
    run = compose(
        env,
        "run",
        "-d",
        "--no-deps",
        "--name",
        SWEEPER,
        "-v",
        f"{SIM_DIR}:/opt/sovra-gpu-sim:ro",
        "-v",
        f"{LISTINGS[0]}:/run/sovra-gpu-sim:ro",
        "-e",
        f"PATH={SIM_PATH}",
        "orphan-sweeper",
    )
    if run.returncode != 0:
        raise RuntimeError(run.stderr[-2000:])


def device(n: int) -> str:
    return f"GPU-00000000-0809-4f10-8000-{n:012d}"


def listing(name: str, text: str) -> None:
    """Write one simulated nvidia-smi listing atomically into the directory the sweeper reads
    (mounted read-only into it)."""
    tmp = LISTINGS[0] / f".{name}"
    tmp.write_text(text, encoding="utf-8")
    tmp.chmod(0o644)
    os.replace(tmp, LISTINGS[0] / name)


def seed_lease(
    env: dict[str, str], org: str, n: int, *, released: bool = False, lease: str | None = None
) -> str:
    """One never-beaten local lease on simulated device n, acquired an hour ago (superuser, past
    the one-way triggers: the clock moved); `released` inserts it already released, as a killed
    pass left it (in the one statement: the running sweeper never sees it active)."""
    lease = lease or str(uuid.uuid4())
    state = "'released', now()" if released else "'active', NULL"
    psql(
        env,
        "SET session_replication_role = replica; "
        "INSERT INTO compute_device_leases (id, organization_id, provider, device_uuid, "
        "device_index, device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, "
        "state, released_at, acquired_at, created_by) VALUES "
        f"('{lease}', '{org}', 'local_nvidia', '{device(n)}', {n}, "
        f"'SIMULATED GPU (FTF-0809-P3-F1)', 85899345920, 'holder-f1-{n}', 1073741824, {state}, "
        "now() - interval '1 hour', 'ftf-0809-p3-f1-test')",
    )
    return lease


def seed_record(env: dict[str, str], org: str, lease: str) -> None:
    """The TERMINATING record a killed pass leaves, written as sovra_worker (FTF-R008-P3c) through the product's
    own store inside the sweeper container (row-level security applies)."""
    script = (
        "import asyncio, os, sys, uuid\n"
        "os.environ['PGPASSWORD'] = open('/run/secrets/sovra_db_sovra_worker').read()\n"
        "from workers.training import verified_termination as vt\n"
        "from workers.training.reconciliation_binding import SqlReconciliationStore\n"
        "org, lease = sys.argv[1], sys.argv[2]\n"
        "store = SqlReconciliationStore.from_environment(os.environ, uuid.UUID(org), "
        "scope=vt.scope_digest('local_nvidia'), request_id='req-f1-killed')\n"
        "key = f'{org}/{lease}/{lease}'\n"
        "asyncio.run(store.read(key))\n"
        "asyncio.run(store.write(vt.ReconciliationRecord(key=key, organization_id=org, "
        "project_id='unbound', job_id=lease, lease_id=lease, provider='local_nvidia', "
        "state='TERMINATING', attempts=0, last_code='intent', pending_charges_open=True, "
        "request_id='req-f1-killed')))\n"
    )
    cid = SWEEPER
    done = sh(["docker", "exec", cid, "python", "-c", script, org, lease])
    if done.returncode != 0:
        raise RuntimeError(done.stderr[-1200:])


def lease_state(env: dict[str, str], lease: str) -> str:
    return psql(env, f"SELECT state FROM compute_device_leases WHERE id = '{lease}'")


def record_state(env: dict[str, str], lease: str) -> str:
    return psql(
        env,
        "SELECT coalesce(string_agg(state || ':' || pending_charges_open::text, ','), '') "
        f"FROM compute_reconciliation_records WHERE lease_id = '{lease}'",
    )


def wait_for(predicate: Any, seconds: float, step: float = 3) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def log_lines(env: dict[str, str]) -> tuple[str, list[dict[str, Any]]]:
    done = sh(["docker", "logs", SWEEPER])
    raw = done.stdout + done.stderr
    parsed = []
    for line in raw.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            parsed.append(item)
    return raw, parsed


def pass_lines(env: dict[str, str]) -> list[dict[str, Any]]:
    return [x for x in log_lines(env)[1] if "gpu_processes" in x and "event" not in x]


def findings_of(env: dict[str, str], org: str) -> dict[str, set[str]]:
    seen: dict[str, set[str]] = {}
    for line in pass_lines(env):
        for item in line.get("organizations") or []:
            if item.get("organization_id") != org:
                continue
            for finding in item.get("findings") or []:
                seen.setdefault(str(finding.get("lease_id")), set()).add(
                    str(finding.get("classification"))
                )
    return seen


def not_shipped() -> None:
    """The simulated tool exists only in tests/ and this test's command line."""
    marks = ("sovra-gpu-sim", "ftf_0809_p3_f1_gpu_sim")
    shipped = pl.COMPOSE.read_text(encoding="utf-8")
    check(
        "T1",
        "the shipped compose file names no simulated tool, mount or PATH",
        not any(m in shipped for m in marks),
    )
    probe = sh(
        [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "sh",
            FACTORY_IMAGE,
            "-c",
            "command -v nvidia-smi || echo no-nvidia-smi; ls /opt/sovra-gpu-sim 2>&1 || true",
        ]
    )
    check(
        "T2",
        "the Factory image holds no nvidia-smi and no simulator directory",
        probe.stdout.splitlines()[:1] == ["no-nvidia-smi"] and "No such file" in probe.stdout,
        probe.stdout[-400:],
    )
    enumerations = [
        ROOT / "tests/tasks/test_ftf_0803.py",
        ROOT / "tests/integration/test_internal_placement.py",
        *sorted((ROOT / "infra").rglob("*")),
    ]
    named = [
        str(f.relative_to(ROOT))
        for f in enumerations
        if f.is_file() and any(m in f.read_text(encoding="utf-8", errors="replace") for m in marks)
    ]
    check(
        "T3",
        "no FTF-0803 or placement enumeration and no file under infra/ names the simulated tool",
        named == [],
        named,
    )


def run(base: dict[str, str]) -> None:
    org = str(uuid.uuid4())
    env = {**base, "SOVRA_SWEEP_ORGANIZATIONS": org}
    start(env)
    listing("gpus", "".join(f"{device(n)}\n" for n in range(1, 10)))
    listing("apps", "")
    start_sweeper(env)
    suffix = org[-12:]
    psql(
        env,
        "INSERT INTO organizations (id, name, slug) VALUES "
        f"('{org}', 'P3F1 {suffix}', 'p3f1-{suffix}') ON CONFLICT (id) DO NOTHING",
    )

    # --- phase 1: every device free ---
    l1 = seed_lease(env, org, 1)
    # The killed pass's record is written BEFORE its lease is visible: the running sweeper never
    # writes a record for a lease it cannot see, so it cannot race the seed for the key.
    k1, k2 = str(uuid.uuid4()), str(uuid.uuid4())
    seed_record(env, org, k1)
    seed_lease(env, org, 2, lease=k1)
    seed_record(env, org, k2)
    seed_lease(env, org, 3, released=True, lease=k2)
    seeded_at = time.monotonic()
    done = wait_for(
        lambda: all(record_state(env, x) == "CLEARED:false" for x in (l1, k1, k2)),
        2 * EVERY + 90,
    )
    took = time.monotonic() - seeded_at
    states = {x: (lease_state(env, x), record_state(env, x)) for x in (l1, k1, k2)}
    check(
        "L1",
        f"with nobody invoking anything, a never-beaten lease whose device shows no compute "
        f"process is released and its record CLEARED ({took:.0f} s)",
        done and states[l1] == ("released", "CLEARED:false"),
        states,
    )
    check(
        "K1",
        "a pass killed after the intent write: a later pass releases the lease, CLEARs the record",
        states[k1] == ("released", "CLEARED:false"),
        states,
    )
    found = findings_of(env, org)
    check(
        "K2",
        "a pass killed after the release, before CLEARED: a later pass re-drives the record to "
        "CLEARED (record_cleared)",
        states[k2] == ("released", "CLEARED:false") and "record_cleared" in found.get(k2, set()),
        (states, found.get(k2)),
    )
    cid = SWEEPER
    check(
        "H1",
        "...and the configured sweeper is healthy",
        wait_for(lambda: health(cid) == "healthy", 90),
        health(cid),
    )
    lines = pass_lines(env)
    check(
        "H2",
        "each pass reports the GPU-process check `checked` (no unattributed device) and SWEPT",
        bool(lines)
        and lines[-1].get("status") == "SWEPT"
        and lines[-1].get("gpu_processes") == {"check": "checked", "unattributed_devices": 0},
        lines[-1:],
    )

    # --- phase 2: a compute process on a leased device, and one on an unleased device ---
    l2 = seed_lease(env, org, 4)
    listing("apps", f"{device(4)}, {PIDS[0]}\n{device(9)}, {PIDS[1]}\n")
    held = wait_for(
        lambda: record_state(env, l2).startswith("RECONCILIATION_REQUIRED"), 2 * EVERY + 90
    )
    raw, events = log_lines(env)
    reconciliation = [
        e for e in events if e.get("event") == "reconciliation_alert" and e.get("lease_id") == l2
    ]
    check(
        "L2",
        "a never-beaten lease whose device still shows a compute process is held: the lease "
        "active, its record RECONCILIATION_REQUIRED with the charge open, a reconciliation_alert",
        held
        and lease_state(env, l2) == "active"
        and record_state(env, l2) == "RECONCILIATION_REQUIRED:true"
        and bool(reconciliation),
        (lease_state(env, l2), record_state(env, l2), reconciliation[-1:]),
    )
    wait_for(
        lambda: any(e.get("code") == "unattributed_gpu_process" for e in log_lines(env)[1]),
        2 * EVERY + 30,
    )
    raw, events = log_lines(env)
    unattributed = [
        e.get("device_uuid")
        for e in events
        if e.get("event") == "sweeper_alert" and e.get("code") == "unattributed_gpu_process"
    ]
    check(
        "U1",
        "a compute process on a device with no lease is alerted by the device's UUID only",
        bool(unattributed) and set(unattributed) == {device(9)},
        unattributed,
    )
    live = sh(["docker", "exec", cid, "cat", "/run/sovra-sweeper/liveness.json"]).stdout
    check(
        "U2",
        "no pid from the listing appears in any sweeper log line or the liveness file",
        bool(raw) and bool(live) and not any(pid in raw + live for pid in PIDS),
        [pid for pid in PIDS if pid in raw + live],
    )
    check(
        "A1",
        "...the held lease is unresolved work: the sweeper turns unhealthy and its health check "
        "says why (`sweeper attention`, not `blocked`)",
        wait_for(lambda: health(cid) == "unhealthy", 120)
        and health_output(cid) == "sweeper attention",
        (health(cid), health_output(cid)),
    )
    live = sh(["docker", "exec", cid, "cat", "/run/sovra-sweeper/liveness.json"]).stdout
    lines = pass_lines(env)
    check(
        "A2",
        "...the liveness file says ATTENTION and the pass line carries health ATTENTION and "
        "needs_attention",
        '"ATTENTION"' in live
        and bool(lines)
        and lines[-1].get("health") == "ATTENTION"
        and lines[-1].get("needs_attention") is True,
        (live, lines[-1:]),
    )

    # --- phase 3: the busy device frees; a process on the unleased device remains ---
    listing("apps", f"{device(9)}, {PIDS[1]}\n")
    cleared = wait_for(lambda: record_state(env, l2) == "CLEARED:false", 2 * EVERY + 90)
    check(
        "A3",
        "the device frees: a later pass releases the held lease and CLEARs its record",
        cleared and lease_state(env, l2) == "released",
        (lease_state(env, l2), record_state(env, l2)),
    )
    check(
        "A4",
        "...and the sweeper is healthy again although an unattributed_gpu_process alert keeps "
        "being raised (information, not the sweeper's unresolved work)",
        wait_for(lambda: health(cid) == "healthy", 120)
        and health_output(cid) == "sweeper healthy"
        and pass_lines(env)[-1].get("gpu_processes", {}).get("unattributed_devices") == 1
        and pass_lines(env)[-1].get("health") == "SWEPT",
        (health(cid), health_output(cid), pass_lines(env)[-1:]),
    )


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
    scratch = tempfile.TemporaryDirectory()
    LISTINGS.append(Path(scratch.name))
    LISTINGS[0].chmod(0o755)
    try:
        image()
        not_shipped()
        run(base)
    except Exception as exc:  # noqa: BLE001 -- reported, then the stack is removed
        check("SETUP", "the stack could be started and seeded", False, exc)
        print(compose(base, "logs", "--tail", "80").stdout[-8000:])
        print(sh(["docker", "logs", "--tail", "80", SWEEPER]).stderr[-4000:])
    finally:
        sh(["docker", "rm", "-f", SWEEPER])
        compose(base, "down", "-v", "--remove-orphans", timeout=600)
        scratch.cleanup()
    left = (
        sh(
            [
                "docker",
                "ps",
                "-a",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={PROJECT}",
            ]
        ).stdout.split()
        + sh(["docker", "ps", "-a", "-q", "--filter", f"name={SWEEPER}"]).stdout.split()
    )
    check("T4", "no test container is left after teardown", not left, left)
    if FAILURES:
        print(f"\n{CID} deployed sweeper on a simulated GPU: {len(FAILURES)} FAILED")
        for failure in FAILURES:
            print("  -", failure)
        return 1
    print(f"\n{CID} deployed sweeper on a simulated GPU: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
