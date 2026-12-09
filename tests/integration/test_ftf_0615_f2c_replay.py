#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0615 F2-C -- a lost commit acknowledgement, then the retry, in PostgreSQL and SeaweedFS.

Real services: PostgreSQL 16 (migration owner + the restricted `sovra_app` role the worker uses,
row-level security), the SeaweedFS S3 API (the compose `s3` service, booted when nothing
answers), the pinned Inspect AI under the FTF-R004 bridge. Every attempt is `python -m
workers.evaluation run-development-suite` as a SUBPROCESS with the production adapter registry.

The worker reaches PostgreSQL through a local proxy that watches what the worker sends:

  a. LOST ACKNOWLEDGEMENT: once the worker has sent the run's `INSERT INTO evaluation_runs`, the
     proxy forwards its COMMIT to PostgreSQL and then drops the connection before relaying the
     server's reply. Attempt 1 exits 3, `evaluation_store_unavailable`, never reported recorded.
     The commit did land: the run row exists, read through a separate owner connection BEFORE
     the retry (so this cannot pass on a commit that never reached the server). Attempt 2, the
     same bridge run id straight to PostgreSQL, exits 0 `recorded`, `replayed`, with that run's
     id and its STORED status and outcomes; no row and no artifact object is added. A retry
     under the same id with other limits, or in another tenant namespace, is another run:
     `evaluation_run_conflict`.
  b. CONTROL: the proxy drops the COMMIT itself (it never reaches PostgreSQL). Attempt 1 exits 3
     and nothing is stored; the retry runs the suite and records a NEW run (not a replay).

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0615_f2c_replay.py
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-0615-F2-C"
EXERCISES = (
    "workers.evaluation.__main__",
    "workers.evaluation.job_runner",
    "app.evaluation.evaluation_run_store",
)
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        for failure in FAILURES[:80]:
            print(failure, file=sys.stderr)
        print(f"{CID}: {len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"{CID} lost acknowledgement and replay real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CommitProxy:
    """A local TCP proxy to PostgreSQL. After the client has sent `INSERT INTO evaluation_runs`,
    the next COMMIT is either forwarded and its reply dropped (`mode="lose_ack"`) or not
    forwarded at all (`mode="drop_commit"`); either way the connection is then closed."""

    def __init__(self, target: tuple[str, int], mode: str) -> None:
        self.target, self.mode = target, mode
        self.armed = threading.Event()  # the run's INSERT was seen
        self.commit_forwarded = threading.Event()
        self.commit_dropped = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _close(self, *socks: socket.socket) -> None:
        # shutdown first: a plain close() while the other pipe thread is blocked in recv() on the
        # same socket sends no FIN, and the worker would wait for the reply forever
        for s in socks:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                s.close()

    def _upstream(
        self, client: socket.socket, server: socket.socket, gone: threading.Event
    ) -> None:
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                if b"INSERT INTO evaluation_runs" in data:
                    self.armed.set()
                if self.armed.is_set() and b"COMMIT" in data and not gone.is_set():
                    if self.mode == "drop_commit":
                        self.commit_dropped.set()
                        gone.set()
                        break
                    gone.set()  # set first: the reply must never be relayed
                    server.sendall(data)
                    self.commit_forwarded.set()
                    continue
                server.sendall(data)
        except OSError:
            pass
        finally:
            if gone.is_set() and self.mode == "drop_commit":
                self._close(client, server)

    def _downstream(
        self, client: socket.socket, server: socket.socket, gone: threading.Event
    ) -> None:
        try:
            while True:
                data = server.recv(65536)
                if not data or gone.is_set():
                    break
                client.sendall(data)
        except OSError:
            pass
        finally:
            self._close(client, server)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            server = socket.create_connection(self.target)
            gone = threading.Event()
            threading.Thread(
                target=self._upstream, args=(client, server, gone), daemon=True
            ).start()
            threading.Thread(
                target=self._downstream, args=(client, server, gone), daemon=True
            ).start()

    def close(self) -> None:
        self._stop.set()
        self._listener.close()
        self._thread.join(5)


def _via(url: str, port: int) -> str:
    parts = urlsplit(url)
    user, _, _ = parts.netloc.rpartition("@")
    return urlunsplit(parts._replace(netloc=f"{user}@127.0.0.1:{port}"))


def main() -> None:
    p1 = _load("test_ftf_0614_p1_case_artifacts.py")
    migration_url = p1._required_env("SOVRA_DATABASE_URL")
    app_password = p1._required_env("SOVRA_APP_DB_PASSWORD")
    done = p1._alembic(["upgrade", "head"], migration_url)
    check(f"alembic upgrade head\n{done.stderr[-600:]}", done.returncode == 0)
    if FAILURES:
        _finish()
    app_url = p1._app_role_url(migration_url, app_password)
    owner = create_engine(migration_url)
    app_engine = create_engine(app_url)
    w = p1.seed(owner, sessionmaker(bind=app_engine, expire_on_commit=False))
    app_engine.dispose()
    org1, project, suite = w["org1"], w["p1"], w["suite"]

    def rows(sql: str, **params: Any) -> list[dict[str, Any]]:
        with owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    def counts() -> tuple[int, int]:
        return (
            int(rows("SELECT count(*) AS n FROM evaluation_runs")[0]["n"]),
            int(rows("SELECT count(*) AS n FROM evaluation_case_results")[0]["n"]),
        )

    s3lab = _load("test_ftf_0501_direct_upload_s3.py")
    endpoint, credentials = s3lab._load_endpoint_and_credentials()
    booted = False
    try:
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=3.0)
    except TimeoutError:
        s3lab.compose("up", "-d", "s3")
        booted = True
        s3lab._wait_for_tcp(endpoint.host, endpoint.port, timeout_seconds=90.0)
    s3lab._wait_for_s3_http_ready(endpoint, timeout_seconds=90.0)
    bucket = f"sovra-eval-{uuid.uuid4().hex[:12]}"
    s3 = S3Client(endpoint, credentials, timeout_seconds=60.0)
    s3.create_bucket(bucket)

    def objects() -> int:
        return len(s3.list_object_versions(bucket))

    env = {
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_EVALUATION_WORKER_ID": "eval-worker-0615-f2c",
        "SOVRA_EVALUATION_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
        "SOVRA_EVALUATION_S3_BUCKET": bucket,
        "SOVRA_EVALUATION_S3_ACCESS_KEY": credentials.access_key,
        "SOVRA_EVALUATION_S3_SECRET_KEY": credentials.secret_key,
        "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
        "SOVRA_EVALUATION_S3_REGION": endpoint.region,
    }
    fingerprint = jr.ADAPTERS["reference_tool_backend"].build().attest().source_fingerprint
    target = urlsplit(app_url)
    target_addr = (target.hostname or "127.0.0.1", target.port or 5432)

    def attempt(
        bridge: str, database_url: str, max_steps: str = "6", namespace: str = "tenant-a"
    ) -> tuple[int, dict[str, Any] | None, str]:
        args = [
            "run-development-suite",
            "--organization-id", str(org1),
            "--project-id", str(project),
            "--suite-id", str(suite),
            "--model-version-id", str(w["v1"]),
            "--adapter", "reference_tool_backend",
            "--expected-source-fingerprint", fingerprint,
            "--tenant-namespace", namespace,
            "--bridge-run-id", bridge,
            "--max-steps", max_steps,
            "--case-seconds", "20",
            "--run-seconds", "120",
            "--allowed-tool", "search_records",
        ]  # fmt: skip
        proc = subprocess.run(
            [sys.executable, "-m", "workers.evaluation", *args],
            cwd=str(ROOT),
            env={
                **{k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")},
                **env,
                "SOVRA_DATABASE_URL": database_url,
            },
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        try:
            doc = json.loads(proc.stdout.strip()) if proc.stdout.strip() else None
        except ValueError:
            doc = None
        return proc.returncode, doc, proc.stderr[-800:]

    def stored_run(bridge: str) -> list[dict[str, Any]]:
        return rows(
            "SELECT id, status FROM evaluation_runs WHERE bridge_run_id = :b AND project_id = :p",
            b=bridge,
            p=project,
        )

    # ---- a. the commit lands, its acknowledgement is lost ------------------------------------------
    bridge = f"f2c-ack-{uuid.uuid4().hex[:8]}"
    proxy = CommitProxy(target_addr, "lose_ack")
    try:
        code, doc, err = attempt(bridge, _via(app_url, proxy.port))
    finally:
        proxy.close()
    check(
        f"a. the proxy saw the run's INSERT and forwarded its COMMIT, then dropped the reply ({proxy.armed.is_set()}, {proxy.commit_forwarded.is_set()})",
        proxy.armed.is_set() and proxy.commit_forwarded.is_set(),
    )
    check(
        f"a. attempt 1 exits 3, evaluation_store_unavailable, never reported recorded ({code}, {doc}, {err!r})",
        code == 3
        and bool(doc)
        and (doc["status"], doc["code"]) == ("blocked", "evaluation_store_unavailable")
        and doc["evaluation_run_id"] is None,
    )
    landed = stored_run(bridge)
    check(
        f"a. the commit did land: the run row exists, read by a separate owner connection before the retry ({landed})",
        len(landed) == 1,
    )
    if not landed:
        _finish()
    before, before_objects = counts(), objects()
    stored_outcomes = {
        str(r["case_id"]): (r["termination_reason"] or r["status"])
        for r in rows(
            "SELECT case_id, status, termination_reason FROM evaluation_case_results WHERE evaluation_run_id = :r",
            r=landed[0]["id"],
        )
    }
    code, doc, err = attempt(bridge, app_url)
    check(
        f"a. attempt 2 (same bridge run id) exits 0: recorded, replayed, that run's id and STORED status ({code}, {doc}, {err!r})",
        code == 0
        and bool(doc)
        and doc["status"] == "recorded"
        and doc["replayed"] is True
        and doc["evaluation_run_id"] == str(landed[0]["id"])
        and doc["run_status"] == landed[0]["status"],
    )
    case_keys = {str(v): k for k, v in w["cases"].items()}
    check(
        f"a. ... with each case's stored outcome ({doc and doc.get('case_outcomes')})",
        bool(doc)
        and doc["case_outcomes"]
        == {case_keys[case_id]: outcome for case_id, outcome in stored_outcomes.items()},
    )
    check(
        f"a. ... and nothing was added: no row, no artifact object ({counts()} == {before}, {objects()} == {before_objects})",
        counts() == before and objects() == before_objects,
    )

    code, doc, err = attempt(bridge, app_url, max_steps="7")
    check(
        f"a. a retry under the same bridge run id with other limits is not the same run: exit 3, evaluation_run_conflict, nothing added ({code}, {doc and doc.get('code')})",
        code == 3
        and bool(doc)
        and doc["code"] == "evaluation_run_conflict"
        and doc["replayed"] is None
        and counts() == before
        and objects() == before_objects,
    )

    code, doc, err = attempt(bridge, app_url, namespace="tenant-b")
    check(
        f"a. ... and so is a retry in another tenant namespace: exit 3, evaluation_run_conflict, nothing added ({code}, {doc and doc.get('code')})",
        code == 3
        and bool(doc)
        and doc["code"] == "evaluation_run_conflict"
        and counts() == before
        and objects() == before_objects,
    )

    # ---- b. control: the COMMIT never reaches PostgreSQL ------------------------------------------
    bridge = f"f2c-drop-{uuid.uuid4().hex[:8]}"
    before = counts()
    proxy = CommitProxy(target_addr, "drop_commit")
    try:
        code, doc, err = attempt(bridge, _via(app_url, proxy.port))
    finally:
        proxy.close()
    check(
        f"b. the proxy dropped the COMMIT itself ({proxy.commit_dropped.is_set()}, forwarded {proxy.commit_forwarded.is_set()})",
        proxy.commit_dropped.is_set() and not proxy.commit_forwarded.is_set(),
    )
    check(
        f"b. attempt 1 exits 3, evaluation_store_unavailable; nothing stored ({code}, {doc and doc.get('code')}, {stored_run(bridge)}, {counts()} == {before})",
        code == 3
        and bool(doc)
        and doc["code"] == "evaluation_store_unavailable"
        and stored_run(bridge) == []
        and counts() == before,
    )
    before_objects = objects()
    code, doc, err = attempt(bridge, app_url)
    recorded = stored_run(bridge)
    check(
        f"b. the retry runs the suite and records a NEW run, not a replay ({code}, {doc}, {err!r})",
        code == 0
        and bool(doc)
        and doc["status"] == "recorded"
        and doc["replayed"] is False
        and len(recorded) == 1
        and doc["evaluation_run_id"] == str(recorded[0]["id"])
        and objects() > before_objects,
    )

    owner.dispose()
    if booted:
        s3lab.compose("stop", "s3", check_exit=False)
    _finish()


if __name__ == "__main__":
    main()
