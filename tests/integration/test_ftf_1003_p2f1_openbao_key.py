#!/usr/bin/env python3
# ruff: noqa: E501
"""FTF-1003-P2-F1: the serving endpoint key resolved by the CLI's own `OpenBaoSecretSource` from a
LIVE OpenBao server (the pinned build CI already makes), on the live path: `serving start`
against live Postgres with the stand-in engine (the GPU host is the recorded FTF-0705 double, as in
test_ftf_1003_p2_serving.py). Proves:

  * FTF-1006-P3a: the engine's key is the deployment's OWN key, minted at start and written to
    OpenBao at `<host path>/deployments/<deployment id>` (never the host's shared key); the record
    carries exactly that reference; the controller's authenticated readiness probe uses it -- the
    record reaches `ready`; after the deployment stops the key is gone from OpenBao;
  * a reference to a field OpenBao does not hold is BLOCKED `secret_unavailable`: nothing leased,
    no record, exit 3.

Run after test_ftf_1003_p2_serving.py in the vllm-serving-adapter-integration job (Postgres up,
SOVRA_DATABASE_URL / SOVRA_APP_DB_PASSWORD set, `bao` on PATH or SOVRA_BAO_BINARY).
Exit 0 = proven, 1 = failed; never skipped.
"""

from __future__ import annotations

import importlib.util
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps" / "api"), str(ROOT / "tests" / "tasks")]

CID = "FTF-1003-P2-F1-OPENBAO"
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


p2i = _load("ftf1003p2_for_openbao", ROOT / "tests" / "integration" / "test_ftf_1003_p2_serving.py")
p1 = p2i.p1


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_openbao(tmp: Path) -> tuple[subprocess.Popen[str], str, str, str]:
    """An OpenBao dev server with TLS (its own CA). Returns (process, address, token, CA file)."""
    certs = tmp / "bao-tls"
    certs.mkdir()
    address, token = f"127.0.0.1:{free_port()}", secrets.token_hex(16)
    binary = os.environ.get("SOVRA_BAO_BINARY") or shutil.which("bao") or "bao"
    process = subprocess.Popen(
        [
            binary,
            "server",
            "-dev",
            "-dev-tls",
            f"-dev-tls-cert-dir={certs}",
            f"-dev-listen-address={address}",
            f"-dev-root-token-id={token}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    deadline, ca = time.monotonic() + 60, ""
    while time.monotonic() < deadline and not ca:
        for found in sorted(certs.glob("*-ca.pem")):
            try:
                context = ssl.create_default_context(cafile=str(found))
                with urllib.request.urlopen(  # noqa: S310 -- the local dev server
                    f"https://{address}/v1/sys/health", context=context, timeout=2
                ):
                    ca = str(found)
            except OSError:
                pass
        time.sleep(0.5)
    check("the OpenBao dev server answers over TLS with its own CA", bool(ca))
    return process, f"https://{address}", token, ca


def main() -> None:
    from packages.litellm_client import secret_manager_integration as smi
    from sqlalchemy import create_engine, text

    migration_url = p2i._required_env("SOVRA_DATABASE_URL")
    app_url = p2i._app_role_url(migration_url, p2i._required_env("SOVRA_APP_DB_PASSWORD"))
    done = p2i._alembic(["upgrade", "head"], migration_url)
    check("alembic upgrade head", done.returncode == 0)
    owner = create_engine(migration_url)
    fx = p1.Fixture()
    tmp = Path(tempfile.mkdtemp(prefix="ftf1003-openbao-"))
    bao, address, token, ca = start_openbao(tmp)
    try:
        ids = p2i.seed(owner, fx)
        os.environ["SSL_CERT_FILE"] = ca
        key = "sk-" + secrets.token_hex(16)
        config = smi.OpenBaoConfig.from_env(
            {"SOVRA_OPENBAO_ADDR": address, "SOVRA_OPENBAO_TOKEN": token}
        )
        ref = smi.store_secret_ref(
            config=config, mount="secret", path="sovra/serving/support", field="api-key", value=key
        )
        run_dir = fx.base / "run"
        run_dir.mkdir()
        serving = fx.base / "serving.json"
        serving.write_text(json.dumps(p2i.SERVING))
        env = {k: v for k, v in os.environ.items() if k not in ("FTF1003_TEST_API_KEY",)} | {
            "SOVRA_DATABASE_URL": app_url,
            "SOVRA_OPENBAO_ADDR": address,
            "SOVRA_OPENBAO_TOKEN": token,
            "SSL_CERT_FILE": ca,
            "SOVRA_SERVING_BIND_HOST": "127.0.0.1",
            "SOVRA_SERVING_PORT": str(free_port()),
            "SOVRA_SERVING_ENGINE_PORT": str(free_port()),
            "SOVRA_SERVING_HEALTH_PORT": str(free_port()),
            "SOVRA_SERVING_API_KEY_REF": ref,
            "SOVRA_SERVING_APPROVED_ROOTS": str(fx.root),
            "SOVRA_SERVING_RUN_DIR": str(run_dir),
            "SOVRA_SERVING_MIN_VRAM_GB": "8",
            "SOVRA_SERVING_PROBE_INTERVAL_S": "0.2",
            "SOVRA_SERVING_STARTUP_TIMEOUT_S": "120",
            "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(fx.base),
            "FTF1003_ENGINE_COMMAND": json.dumps([sys.executable, str(p2i.STAND_IN), "serve"]),
            "PYTHONPATH": f"{ROOT}{os.pathsep}{ROOT / 'apps' / 'api'}",
        }
        scope = ["--organization-id", str(ids["org1"]), "--project-id", str(ids["p1"])]

        def start(deployment_key: str, run_env: dict[str, str]) -> subprocess.Popen[str]:
            return subprocess.Popen(
                [
                    sys.executable,
                    str(p2i.HARNESS),
                    "serving",
                    "start",
                    *scope,
                    "--model-version-id",
                    str(ids["approved"]),
                    "--deployment-key",
                    deployment_key,
                    "--config",
                    str(serving),
                    "--min-free-storage-gb",
                    "1",
                ],
                cwd=str(ROOT),
                env=run_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

        proc = start("openbao-key", env)
        row = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and row is None:
            with owner.connect() as conn:
                row = conn.execute(
                    text(
                        f"SELECT id, state, engine_key_ref FROM {p2i.TABLE} WHERE deployment_key = 'openbao-key' AND state = 'ready'"
                    )
                ).first()
            time.sleep(0.3)
        check("the record reaches ready (the probe authenticated with the OpenBao key)", row)
        if row is not None:
            record = json.loads((run_dir / str(row[0]) / "stand-in-record.json").read_text())
            own_ref = f"openbao://secret/sovra/serving/support/deployments/{row[0]}/api-key"
            check(
                f"the record carries the deployment's own key reference ({row[2]})",
                row[2] == own_ref,
            )
            try:
                minted = smi.resolve_secret_ref(own_ref, config=config)
            except Exception as exc:  # noqa: BLE001 -- reported
                minted = f"<{type(exc).__name__}>"
            engine_key = record["env"].get("VLLM_API_KEY")
            check(
                "the engine received exactly the deployment's own key as written to OpenBao, never the host key",
                engine_key == minted and bool(engine_key) and engine_key != key,
            )
            check(
                "the controller's authenticated requests carried that key",
                any(r.get("auth") for r in record["requests"]),
            )
            done = subprocess.run(
                [
                    sys.executable,
                    str(p2i.HARNESS),
                    "serving",
                    "stop",
                    *scope,
                    "--deployment-id",
                    str(row[0]),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            answer = json.loads(done.stdout.splitlines()[-1])
            check(f"stop -> TERMINATED ({answer})", answer.get("status") == "TERMINATED")
            # FTF-1006-P3a: the stop also unregisters the deployment's gateway bindings (none here)
            check(
                f"the stop answer reports its gateway unregistration ({answer.get('gateway')})",
                answer.get("gateway") == [],
            )
        output, _ = proc.communicate(timeout=60)
        check(
            "neither the host key nor the deployment's key appears in the controller's output",
            key not in output and (row is None or engine_key not in output),
        )
        if row is not None:
            try:
                smi.resolve_secret_ref(own_ref, config=config)
                gone = False
            except Exception:  # noqa: BLE001 -- not found is the expected answer
                gone = True
            check("after the deployment ends its key is deleted from OpenBao", gone)
            check("the host key is untouched", smi.resolve_secret_ref(ref, config=config) == key)
        # FTF-1006-P3a: a controller that is gone (killed) -- `serving stop` takes over the
        # deployment and deletes its key, which the dead controller never did
        import signal

        lost = start("openbao-lost", env)
        lost_row = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and lost_row is None:
            with owner.connect() as conn:
                lost_row = conn.execute(
                    text(
                        f"SELECT id, engine_key_ref FROM {p2i.TABLE} WHERE deployment_key = 'openbao-lost' AND state = 'ready'"
                    )
                ).first()
            time.sleep(0.3)
        check("a second deployment reaches ready", lost_row)
        if lost_row is not None:
            lost.send_signal(signal.SIGKILL)
            lost.wait(timeout=30)
            check(
                "while its controller is gone, the deployment's key is still in OpenBao",
                smi.resolve_secret_ref(lost_row[1], config=config) not in ("", key),
            )
            done = subprocess.run(
                [
                    sys.executable,
                    str(p2i.HARNESS),
                    "serving",
                    "stop",
                    *scope,
                    "--deployment-id",
                    str(lost_row[0]),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            answer = json.loads(done.stdout.splitlines()[-1])
            try:
                smi.resolve_secret_ref(lost_row[1], config=config)
                gone = False
            except Exception:  # noqa: BLE001 -- not found is the expected answer
                gone = True
            check(
                f"stop of a deployment whose controller is gone -> FAILED controller_lost (the certified answer), its key deleted, its gateway bindings unregistered ({answer.get('status')} {answer.get('code')}, {gone}, {answer.get('gateway')})",
                answer.get("status") == "FAILED"
                and answer.get("code") == "controller_lost"
                and gone
                and answer.get("gateway") == [],
            )
        # a field OpenBao does not hold: BLOCKED secret_unavailable before anything is leased
        missing = {**env, "SOVRA_SERVING_API_KEY_REF": ref.rsplit("/", 1)[0] + "/no-such-field"}
        proc = start("openbao-missing", missing)
        output, _ = proc.communicate(timeout=120)
        last = json.loads(output.splitlines()[-1])
        with owner.connect() as conn:
            # this run's organization and project only (FTF-1006-P3a-F1): a reused database may
            # hold rows of earlier runs
            rows = conn.execute(
                text(
                    f"SELECT count(*) FROM {p2i.TABLE} WHERE deployment_key = 'openbao-missing' "
                    "AND organization_id = :o AND project_id = :p"
                ),
                {"o": str(ids["org1"]), "p": str(ids["p1"])},
            ).scalar()
            leases = conn.execute(
                text("SELECT count(*) FROM compute_device_leases WHERE holder_ref = :h"),
                {"h": f"serving:{ids['p1']}:openbao-missing"},
            ).scalar()
        check(
            f"a missing OpenBao field -> BLOCKED secret_unavailable, exit 3, no record, nothing leased ({proc.returncode} {last} {rows} {leases})",
            proc.returncode == 3
            and last.get("code") == "secret_unavailable"
            and rows == 0
            and leases == 0,
        )
        with owner.connect() as conn:
            held = conn.execute(
                text("SELECT count(*) FROM compute_device_leases WHERE holder_ref = :h"),
                {"h": f"serving:{ids['p1']}:openbao-key"},
            ).scalar()
        check(
            f"the served deployment's lease row exists (the holder naming is right) ({held})",
            held == 1,
        )
    finally:
        bao.terminate()
        bao.wait(timeout=30)
        fx.close()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"{len(FAILURES)} {CID} check(s) failed")
        sys.exit(1)
    print(f"{CID}: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
