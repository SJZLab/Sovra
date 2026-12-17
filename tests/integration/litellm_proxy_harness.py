"""A REAL LiteLLM proxy for the integration proofs (test-only; FTF-1201-F1, reused by FTF-1006-P3).

The organization's LiteLLM gateway is an existing component the Factory never deploys or pins
(spec/component-maintenance.yaml). The proofs still need a real one, so this harness runs the
real proxy as a TEST SERVICE:

- in CI: the published image, pinned by digest (`SOVRA_LITELLM_PROXY_IMAGE`, set by the job;
  the job pins ghcr.io/berriai/litellm main-v1.81.12-stable by digest), as a container on the
  host network;
- on a host without Docker: the same release installed from PyPI into a separate environment,
  named by `SOVRA_LITELLM_PROXY_BIN` (the `litellm` executable of `litellm[proxy]==1.81.12`).

Either way the proxy:
- keeps its models in its OWN database (`store_model_in_db`), a second database the harness
  creates on the job's PostgreSQL with the migration role;
- has a master key generated for this run only (never a stored secret);
- serves over TLS with a certificate from a CA generated for this run
  (tests/integration/h012_tls_fixture.make_ca). The Factory's https-only rule
  (`validate_base_url`) stays intact; the caller trusts the CA the product's normal way, with
  `SSL_CERT_FILE` pointing at a bundle that holds it.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

IMAGE_ENV = "SOVRA_LITELLM_PROXY_IMAGE"
BIN_ENV = "SOVRA_LITELLM_PROXY_BIN"
STARTUP_TIMEOUT_S = 900.0
CONFIG = """model_list: []
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  database_url: os.environ/DATABASE_URL
  store_model_in_db: true
"""


@dataclass(frozen=True)
class Proxy:
    base_url: str  # https://127.0.0.1:<port>
    master_key: str
    ca_bundle: Path  # the system bundle plus this run's CA
    port: int
    database: str = ""  # the proxy's own database URL (FTF-1006-P3a-F1: its spend logs)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _proxy_database(admin_dsn: str, name: str) -> str:
    """A fresh database for the proxy's own tables on the same server; its URL for Prisma."""
    import psycopg

    plain = admin_dsn.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(plain, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f"CREATE DATABASE \"{name}\" ENCODING 'UTF8' TEMPLATE template0")
    parts = urlsplit(plain)
    return urlunsplit((parts.scheme, parts.netloc, f"/{name}", "", ""))


def _drop_database(admin_dsn: str, name: str) -> None:
    import psycopg

    plain = admin_dsn.replace("postgresql+psycopg://", "postgresql://")
    with contextlib.suppress(psycopg.Error), psycopg.connect(plain, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _bundle(ca: Path, directory: Path) -> Path:
    """The system trust store plus this run's CA (only this process trusts it)."""
    system = Path(ssl.get_default_verify_paths().cafile or "/etc/ssl/certs/ca-certificates.crt")
    bundle = directory / "ca-bundle.pem"
    bundle.write_bytes((system.read_bytes() if system.is_file() else b"") + b"\n" + ca.read_bytes())
    return bundle


def call(
    proxy: Proxy,
    method: str,
    path: str,
    key: str,
    body: dict[str, object] | None = None,
) -> tuple[int, object]:
    """A direct admin call to the proxy (setting up users and keys), verified against this
    run's CA."""
    request = urllib.request.Request(
        f"{proxy.base_url}{path}",
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {key}",
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    context = ssl.create_default_context(cafile=str(proxy.ca_bundle))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    try:
        with opener.open(request, timeout=60) as answer:
            raw = answer.read()
            status = answer.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, None


def user_key(proxy: Proxy, user_id: str, role: str) -> str:
    """A key of a new gateway user with `role` (created with the master key)."""
    status, answer = call(
        proxy, "POST", "/user/new", proxy.master_key, {"user_id": user_id, "user_role": role}
    )
    if status != 200 or not isinstance(answer, dict) or type(answer.get("key")) is not str:
        raise RuntimeError(f"the proxy did not create user {user_id} ({status})")
    return str(answer["key"])


@contextlib.contextmanager
def running_proxy(directory: Path, admin_dsn: str) -> Iterator[Proxy]:
    """Starts the real proxy (see the module doc), yields it once it answers over TLS, and
    stops it (container or process) whatever happens."""
    from h012_tls_fixture import make_ca

    image, binary = os.environ.get(IMAGE_ENV, ""), os.environ.get(BIN_ENV, "")
    if not image and not binary:
        raise RuntimeError(f"set {IMAGE_ENV} (CI) or {BIN_ENV} (a host without Docker)")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "tls").mkdir(exist_ok=True)
    tls = make_ca(directory / "tls")
    for item in tls.values():
        item.chmod(0o644)
    (directory / "config.yaml").write_text(CONFIG)
    port = free_port()
    master_key = "sk-" + secrets.token_urlsafe(24)
    database_name = f"litellm_{secrets.token_hex(4)}"
    database = _proxy_database(admin_dsn, database_name)
    env = {"LITELLM_MASTER_KEY": master_key, "DATABASE_URL": database, "STORE_MODEL_IN_DB": "True"}
    args = ["--port", str(port), "--host", "127.0.0.1", "--num_workers", "1"]
    log = open(directory / "proxy.log", "wb")  # noqa: SIM115 -- closed in finally
    name = f"sovra-litellm-{secrets.token_hex(4)}"
    process: subprocess.Popen[bytes] | None = None
    proxy = Proxy(
        f"https://127.0.0.1:{port}", master_key, _bundle(tls["ca"], directory), port, database
    )
    try:
        if image:
            command = [
                "docker", "run", "-d", "--name", name, "--network", "host",
                "-v", f"{directory}:/run/proof:ro",
                *(item for key in env for item in ("-e", key)),
                image, "--config", "/run/proof/config.yaml", *args,
                "--ssl_keyfile_path", f"/run/proof/tls/{tls['key'].name}",
                "--ssl_certfile_path", f"/run/proof/tls/{tls['cert'].name}",
            ]  # fmt: skip
            subprocess.run(command, env={**os.environ, **env}, check=True, stdout=log, stderr=log)
        else:
            # the PyPI proxy does not create its own tables on a fresh database (the image does):
            # apply the release's own Prisma schema first
            bindir = Path(binary).parent
            locate = "import litellm, os; print(os.path.dirname(litellm.__file__))"
            package = subprocess.run(
                [str(bindir / "python"), "-c", locate], capture_output=True, text=True, check=True
            ).stdout.strip()
            schema = str(Path(package) / "proxy" / "schema.prisma")
            subprocess.run(
                [str(bindir / "prisma"), "db", "push", "--skip-generate", "--accept-data-loss",
                 "--schema", schema],
                env={
                    "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                    "HOME": os.environ.get("HOME", str(directory)),
                    "DATABASE_URL": database,
                },
                check=True, stdout=log, stderr=log, cwd=str(directory),
            )  # fmt: skip
            process = subprocess.Popen(  # noqa: S603 -- the harness's own launcher
                [
                    binary,
                    "--config",
                    str(directory / "config.yaml"),
                    *args,
                    "--ssl_keyfile_path",
                    str(tls["key"]),
                    "--ssl_certfile_path",
                    str(tls["cert"]),
                ],  # fmt: skip
                cwd=str(directory),
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": os.environ.get("HOME", str(directory)),
                    **env,
                },
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + STARTUP_TIMEOUT_S
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                break
            with contextlib.suppress(OSError):
                if call(proxy, "GET", "/health/liveliness", master_key)[0] == 200:
                    break
            time.sleep(3)
        else:
            raise RuntimeError("the LiteLLM proxy did not answer in time")
        if process is not None and process.poll() is not None:
            raise RuntimeError("the LiteLLM proxy exited during startup")
        yield proxy
    finally:
        if process is not None:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=30)
            if process.poll() is None:
                process.kill()
        if image:
            subprocess.run(["docker", "logs", name], stdout=log, stderr=log, check=False)
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        log.close()
        shutil.rmtree(directory / "tls", ignore_errors=True)
        _drop_database(admin_dsn, database_name)


def log_tail(directory: Path, lines: int = 40) -> str:
    path = directory / "proxy.log"
    if not path.exists():
        return ""
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
