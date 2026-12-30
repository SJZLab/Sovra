#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,call-arg,index,union-attr,operator,no-untyped-def,no-untyped-call,var-annotated,misc"
# ruff: noqa: E501
"""FTF-0615 F2 -- the evaluation worker into PostgreSQL and SeaweedFS, as a subprocess and mid-run.

Real services: PostgreSQL 16 (migration owner + the restricted `sovra_app` role the worker uses,
row-level security), the SeaweedFS S3 API (the compose `s3` service, booted when nothing answers),
the pinned Inspect AI under the FTF-R004 bridge. Proves:

  a. SMOKE: `python -m workers.evaluation run-development-suite` started as a SUBPROCESS (no
     in-process call), with the PRODUCTION adapter registry (`reference_tool_backend`, nothing
     added), records the run into PostgreSQL with each case's artifacts in SeaweedFS: exit 0, a
     JSON document on stdout, every case read back through the engine-evidence view as a pass
     that completed with one real call, and each artifact object present in the bucket;
  b. LOOP STATE: an idempotent write repeated (one idempotency key) is refused as the loop at its
     FOURTH call, not its third: the first call changed the state and is never counted (the
     loop detector's `state_after == before` condition, which before this proof only the task
     proof separated); the stored row is model_fail, loop_detected, 4 real calls (the
     reference call and the three writes that ran);
  c. LAW 17: PostgreSQL goes away mid-run (the worker reaches it through a local TCP proxy that
     a test adapter cuts during case c-02, after the suite was read): the worker exits 3 with a
     typed `evaluation_store_unavailable`, the run is never reported recorded, and nothing is
     stored;
  d. FTF-0615-F2-D, the sweep of unrecorded case artifacts on the real bucket and rows: an orphan
     written just now is inside the 48 h grace and kept; past it (the sweep's clock moved on) it is
     deleted; every artifact a recorded case row references is kept (read as `sovra_app`); the
     other organization's orphan is untouched until its own sweep; the object store or PostgreSQL
     unreachable is blocked with a typed code and deletes nothing; the `sweep-artifacts` entry
     point sweeps as a subprocess and refuses a grace below the floor.

Requires `SOVRA_DATABASE_URL` (migration owner) and `SOVRA_APP_DB_PASSWORD`.

Run: uv run python3 tests/integration/test_ftf_0615_f2_real_store.py
"""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import io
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
from workers.evaluation import __main__ as entry  # noqa: E402
from workers.evaluation import job_runner as jr  # noqa: E402

from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402
from app.evaluation import evaluation_run_store as store  # noqa: E402
from app.services.storage_semantics_client import S3Client  # noqa: E402

CID = "FTF-0615-F2"
EXERCISES = (
    "workers.evaluation.__main__",
    "workers.evaluation.job_runner",
    "workers.evaluation.loop_detector",
    "workers.evaluation.case_artifact_writer",
    "app.evaluation.evaluation_run_store",
)
FAILURES: list[str] = []
CHECKS = [0]
TERMINATION = ("termination_reason", "tool_loop_detection", "steps_used", "step_unit", "retries")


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
    print(f"{CID} worker into the real store real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name[:-3], HERE / name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _support(name: str) -> Any:
    path = ROOT / "tests" / "support" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"sovra_test_support_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adapters = _support("runaway_adapters")


class CuttableProxy:
    """A local TCP proxy to PostgreSQL. Once `cut` is set it refuses every new connection and
    closes the open ones: from the worker's side the database is gone."""

    def __init__(self, target_host: str, target_port: int) -> None:
        self.target = (target_host, target_port)
        self.cut = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self._open: list[socket.socket] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.refused = 0
        self._thread = threading.Thread(target=self._serve, name="pg-proxy", daemon=True)
        self._thread.start()

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while not self.cut.is_set():
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                with contextlib.suppress(OSError):
                    s.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            if self.cut.is_set():
                with self._lock:
                    for s in self._open:
                        with contextlib.suppress(OSError):
                            s.close()
                    self._open.clear()
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if self.cut.is_set():
                self.refused += 1
                client.close()
                continue
            upstream = socket.create_connection(self.target)
            with self._lock:
                self._open += [client, upstream]
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self.cut.set()
        self._listener.close()
        self._thread.join(5)


def _via(url: str, port: int) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)
    host = f"127.0.0.1:{port}"
    return urlunsplit(parts._replace(netloc=f"{netloc[0]}@{host}" if len(netloc) == 2 else host))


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
    keys = {case_id: key for key, case_id in w["cases"].items()}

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
    env = {
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_EVALUATION_WORKER_ID": "eval-worker-0615-f2",
        "SOVRA_EVALUATION_S3_ENDPOINT": f"{endpoint.scheme}://{endpoint.host}:{endpoint.port}",
        "SOVRA_EVALUATION_S3_BUCKET": bucket,
        "SOVRA_EVALUATION_S3_ACCESS_KEY": credentials.access_key,
        "SOVRA_EVALUATION_S3_SECRET_KEY": credentials.secret_key,
        "SOVRA_EVALUATION_S3_SSE_C_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
        "SOVRA_EVALUATION_S3_REGION": endpoint.region,
    }
    view_engine = create_engine(app_url)
    view_factory = sessionmaker(bind=view_engine, expire_on_commit=False)
    context = TenantContext(org1)

    def args_for(name: str, fingerprint: str, **over: Any) -> list[str]:
        values = {
            "organization-id": str(org1),
            "project-id": str(project),
            "suite-id": str(suite),
            "model-version-id": str(w["v1"]),
            "adapter": name,
            "expected-source-fingerprint": fingerprint,
            "tenant-namespace": "tenant-a",
            "bridge-run-id": f"f2-{uuid.uuid4().hex[:8]}",
            "max-steps": "6",
            "case-seconds": "20",
            "run-seconds": "120",
        }
        tools = over.pop("tools", ("search_records",))
        values.update({k.replace("_", "-"): str(v) for k, v in over.items()})
        args = ["run-development-suite"]
        for key, value in values.items():
            args += [f"--{key}", value]
        for tool in tools:
            args += ["--allowed-tool", tool]
        return args

    built: dict[str, Any] = {}

    def run_in_process(
        name: str, cls: type, environ: dict[str, str] = env, **over: Any
    ) -> tuple[int, dict[str, Any] | None]:
        def build() -> Any:
            built[name] = adapters.build(cls)
            return built[name]

        jr.ADAPTERS[name] = jr.RegisteredAdapter(build=build, entry_kind="signed_container")
        fingerprint = adapters.build(cls).attest().source_fingerprint
        # the bridge refuses to start while this process holds a connected non-local socket
        owner.dispose()
        view_engine.dispose()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(io.StringIO()):
            code = entry.main(args_for(name, fingerprint, **over), environ)
        printed = buffer.getvalue().strip()
        return code, (json.loads(printed) if printed else None)

    def stored(result: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        if not result or not result.get("evaluation_run_id"):
            return {}
        run_id = uuid.UUID(result["evaluation_run_id"])
        with tenant_scoped_session_for(view_factory, context) as s:
            view = store.get_evaluation_engine_evidence(
                s, context, project, run_id, role="evaluator"
            )
        return {keys[uuid.UUID(str(c["case_id"]))]: c for c in view["cases"]}

    def termination(case: dict[str, Any] | None) -> tuple[Any, ...]:
        return tuple((case or {}).get(field) for field in ("status", *TERMINATION))

    completed = ("pass", "completed", "active", 1, "tool_dispatch", 0)

    # ---- a. SMOKE: the module entry as a subprocess, the production registry --------------------
    check(
        "a. the production registry lists exactly the certified reference adapter (nothing added yet)",
        set(jr.ADAPTERS) == {"reference_tool_backend"},
    )
    fingerprint = jr.ADAPTERS["reference_tool_backend"].build().attest().source_fingerprint
    owner.dispose()
    view_engine.dispose()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.evaluation",
            *args_for("reference_tool_backend", fingerprint),
        ],
        cwd=str(ROOT),
        env={**{k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}, **env},
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    try:
        result = json.loads(proc.stdout.strip()) if proc.stdout.strip() else None
    except ValueError:
        result = None
    check(
        f"a. the subprocess exits 0 and prints the recorded run ({proc.returncode}, {proc.stdout[-300:]!r}, {proc.stderr[-600:]!r})",
        proc.returncode == 0
        and bool(result)
        and result["status"] == "recorded"
        and result["run_status"] == "completed"
        and bool(result.get("evaluation_run_id")),
    )
    cases = stored(result)
    check(
        f"a. every case, read back from PostgreSQL, is a pass that completed with one real call ({ {k: termination(v) for k, v in cases.items()} })",
        set(cases) == {"c-01", "c-02", "c-03"}
        and all(termination(c) == completed for c in cases.values()),
    )
    from workers.evaluation import case_artifact_writer as writer

    storage = writer.CaseArtifactStorage.from_env(env)
    references = [
        store.ArtifactReference(case.get(f"{kind}_uri"), case.get(f"{kind}_sha256"))
        for case in cases.values()
        for kind in ("raw_output", "tool_trace")
    ]

    def readable(reference: Any) -> bool:
        """The object is in the run's bucket, readable with the run's SSE-C key, and hashes to
        its stored digest (the production reader checks it)."""
        if not str(reference.uri or "").startswith(f"s3://{bucket}/"):
            return False
        try:
            writer.read_case_artifact(storage, reference, organization_id=org1)
        except Exception:  # noqa: BLE001 -- absent, unreadable or altered: not present
            return False
        return True

    objects = references
    present = [r for r in references if readable(r)]
    check(
        f"a. each case's raw output and tool trace is an object in the run's SeaweedFS bucket ({len(present)}/{len(objects)})",
        len(objects) == 6 and len(present) == 6,
    )

    # ---- b. LOOP STATE: an idempotent write ------------------------------------------------------
    code, result = run_in_process(
        "ftf0615_idempotent_write",
        adapters.IdempotentWrite,
        tools=("search_records", "create_note"),
    )
    cases = stored(result)
    refusals = built["ftf0615_idempotent_write"].refusals
    check(
        f"b. the same idempotent write: the first changes the state and is not counted, the fourth is the loop ({refusals})",
        refusals == [None, None, None, "loop_detected", "loop_detected"],
    )
    check(
        f"b. the stored row: model_fail, loop_detected, 4 real calls -- the reference call and three writes ({code}, {termination(cases.get('c-01'))})",
        code == 0
        and bool(result)
        and result["status"] == "recorded"
        and termination(cases.get("c-01"))
        == ("model_fail", "loop_detected", "active", 4, "tool_dispatch", 0),
    )

    # ---- c. LAW 17: PostgreSQL goes away mid-run ---------------------------------------------------
    target = urlsplit(app_url)
    proxy = CuttableProxy(target.hostname or "127.0.0.1", target.port or 5432)
    adapters.CutsTheDatabase.cut = proxy.cut
    before = counts()
    try:
        code, result = run_in_process(
            "ftf0615_database_gone",
            adapters.CutsTheDatabase,
            dict(env, SOVRA_DATABASE_URL=_via(app_url, proxy.port)),
        )
    except BaseException as exc:  # noqa: BLE001 -- an untyped crash is the failure under test
        code, result = None, {"crashed": f"{type(exc).__name__}: {exc}"}
    finally:
        adapters.CutsTheDatabase.cut = None
        proxy.close()
    check(
        f"c. the database was cut mid-run, after the suite was read through the proxy ({proxy.cut.is_set()}, {proxy.refused} refused)",
        proxy.refused >= 1,
    )
    check(
        f"c. the worker exits 3, blocked with a typed evaluation_store_unavailable, never recorded ({code}, {result})",
        code == 3
        and bool(result)
        and result.get("status") == "blocked"
        and result.get("code") == "evaluation_store_unavailable"
        and result.get("evaluation_run_id") is None
        and not result.get("run_status"),
    )
    check(
        f"c. nothing was stored ({counts()} == {before})",
        counts() == before,
    )

    # ---- d. FTF-0615-F2-D: the sweep of case artifacts no recorded run references ----------------
    from datetime import UTC, datetime, timedelta

    from workers.evaluation import artifact_sweep as sweep

    def put_orphan(organization: uuid.UUID) -> str:
        ref = writer.write_case_artifact(
            storage,
            organization_id=organization,
            case_id=uuid.uuid4(),
            run_key=secrets.token_hex(16),
            kind="raw_output",
            document={"orphan": True},
        )
        return str(ref.uri)

    def in_bucket(uri: str) -> bool:
        key = uri.removeprefix(f"s3://{bucket}/")
        return any(o.get("Key") == key for o in s3.list_objects_page(bucket, prefix=key)[0])

    org2 = w["org2"]
    orphan, foreign = put_orphan(org1), put_orphan(org2)
    recorded = [str(r.uri) for r in references]
    open_org1 = lambda: tenant_scoped_session_for(view_factory, context)  # noqa: E731
    young = sweep.sweep_orphan_artifacts(storage, open_org1, org1)
    check(
        f"d. (b) an unrecorded artifact written just now is inside the grace period: kept ({young.document()})",
        young.status == "swept" and young.deleted == 0 and in_bucket(orphan),
    )
    later = datetime.now(UTC) + timedelta(seconds=sweep.GRACE_FLOOR_SECONDS + 3600)
    swept = sweep.sweep_orphan_artifacts(storage, open_org1, org1, now=later)
    check(
        f"d. (a) past the grace period every unrecorded artifact is deleted from SeaweedFS -- this one and those section c's blocked run wrote before its record failed ({swept.document()})",
        swept.status == "swept"
        and not in_bucket(orphan)
        and swept.deleted == swept.listed - swept.referenced >= 1
        and swept.within_grace == 0,
    )
    check(
        f"d. (c) every artifact of the recorded runs is kept: the rows read as sovra_app reference them ({swept.referenced} referenced)",
        all(in_bucket(u) for u in recorded) and swept.referenced >= len(recorded),
    )
    check(
        "d. (d) another organization's unrecorded artifact is never listed nor deleted",
        in_bucket(foreign),
    )
    # the other organization's sweep, as that tenant, sees only its own prefix and none of org1's rows
    other = sweep.sweep_orphan_artifacts(
        storage,
        lambda: tenant_scoped_session_for(view_factory, TenantContext(org2)),
        org2,
        now=later,
    )
    check(
        f"d. (d) org2's own sweep deletes only org2's orphan and keeps every org1 artifact ({other.document()})",
        other.deleted == 1 and not in_bucket(foreign) and all(in_bucket(u) for u in recorded),
    )
    # the in-flight guard: a run still writing is judged by its NEWEST artifact. Two artifacts of
    # one run, written 3 s apart; the sweep's clock puts the first past the grace, the second not.
    import time as _time

    run_key, case_a = secrets.token_hex(16), uuid.uuid4()
    first = writer.write_case_artifact(
        storage,
        organization_id=org1,
        case_id=case_a,
        run_key=run_key,
        kind="raw_output",
        document={"n": 1},
    )
    _time.sleep(3)
    second = writer.write_case_artifact(
        storage,
        organization_id=org1,
        case_id=uuid.uuid4(),
        run_key=run_key,
        kind="tool_trace",
        document={"n": 2},
    )
    first_key = str(first.uri).removeprefix(f"s3://{bucket}/")
    listed_first = s3.list_objects_page(bucket, prefix=first_key)[0][0]
    first_at = datetime.fromisoformat(str(listed_first["LastModified"]).replace("Z", "+00:00"))
    between = first_at + timedelta(seconds=sweep.GRACE_FLOOR_SECONDS + 1)
    held = sweep.sweep_orphan_artifacts(storage, open_org1, org1, now=between)
    check(
        f"d. a run still writing (its first artifact past the grace, its newest inside it): both kept ({held.document()})",
        in_bucket(str(first.uri)) and in_bucket(str(second.uri)),
    )
    sweep.sweep_orphan_artifacts(storage, open_org1, org1, now=later)
    check(
        "d. ... and once its newest artifact is past the grace too, the unrecorded run is deleted whole",
        not in_bucket(str(first.uri)) and not in_bucket(str(second.uri)),
    )
    # a session scoped to another organization reads none of org1's rows under RLS: refused
    guard = put_orphan(org1)
    crossed = sweep.sweep_orphan_artifacts(
        storage,
        lambda: tenant_scoped_session_for(view_factory, TenantContext(org2)),
        org1,
        now=later,
    )
    check(
        f"d. org1 swept through an org2-scoped session: blocked {sweep.CODE_TENANT_MISMATCH}, every recorded artifact and the orphan kept ({crossed.document()})",
        crossed.code == sweep.CODE_TENANT_MISMATCH
        and in_bucket(guard)
        and all(in_bucket(u) for u in recorded),
    )
    # ListObjectsV2 on the real server, two keys a page: every object, each once
    paged: list[str] = []
    token = ""
    while True:
        page, nxt = s3.list_objects_page(
            bucket, prefix=sweep.artifact_prefix(org1), token=token, max_keys=2
        )
        paged += [str(o["Key"]) for o in page]
        if nxt is None:
            break
        token = nxt
    whole = [
        str(o["Key"]) for o in s3.list_objects_page(bucket, prefix=sweep.artifact_prefix(org1))[0]
    ]
    check(
        f"d. the real ListObjectsV2 paged two at a time returns every object once ({len(paged)} keys, {len(whole)} in one page)",
        len(paged) > 2 and len(paged) == len(set(paged)) and set(paged) == set(whole),
    )
    # (e) Law 17: the object store or the database away -> blocked, typed, nothing deleted
    left = put_orphan(org1)
    dead = socket.socket()
    dead.bind(("127.0.0.1", 0))
    dead_port = dead.getsockname()[1]
    dead.close()
    gone_store = writer.CaseArtifactStorage.from_env(
        dict(env, SOVRA_EVALUATION_S3_ENDPOINT=f"{endpoint.scheme}://127.0.0.1:{dead_port}")
    )
    down = sweep.sweep_orphan_artifacts(gone_store, open_org1, org1, now=later)
    check(
        f"d. (e) the object store unreachable: blocked {sweep.CODE_STORAGE_UNAVAILABLE}, nothing deleted ({down.document()})",
        down.status == "blocked"
        and down.code == sweep.CODE_STORAGE_UNAVAILABLE
        and in_bucket(left),
    )
    gone_db = sessionmaker(bind=create_engine(_via(app_url, dead_port)), expire_on_commit=False)
    down = sweep.sweep_orphan_artifacts(
        storage, lambda: tenant_scoped_session_for(gone_db, context), org1, now=later
    )
    check(
        f"d. (e) the database unreachable: blocked {sweep.CODE_STORE_UNAVAILABLE}, nothing deleted ({down.document()})",
        down.status == "blocked"
        and down.code == sweep.CODE_STORE_UNAVAILABLE
        and in_bucket(left)
        and all(in_bucket(u) for u in recorded),
    )
    # the production entry point, as a subprocess with the worker's own settings
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.evaluation",
            "sweep-artifacts",
            "--organization-id",
            str(org1),
        ],
        cwd=ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    try:
        cli = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        cli = {}
    check(
        f"d. `python -m workers.evaluation sweep-artifacts` sweeps with the 48 h floor: exit 0, the young orphan kept ({proc.returncode}, {cli}, {proc.stderr[-300:]!r})",
        proc.returncode == 0
        and cli.get("status") == "swept"
        and cli.get("deleted") == 0
        and in_bucket(left),
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.evaluation",
            "sweep-artifacts",
            "--organization-id",
            str(org1),
            "--grace-seconds",
            "3600",
        ],
        cwd=ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )
    check(
        f"d. a grace below the floor is refused by the entry point, exit 3 ({proc.returncode}, {proc.stdout[-200:]!r})",
        proc.returncode == 3 and sweep.CODE_GRACE_BELOW_FLOOR in proc.stdout and in_bucket(left),
    )

    view_engine.dispose()
    if booted:
        s3lab.compose("stop", "s3", check_exit=False)
    _finish()


if __name__ == "__main__":
    main()
