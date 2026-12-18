#!/usr/bin/env python3
"""FTF-H027-P4c-B -- the remaining product transports through the declared private boundary.

Control-plane rulings (2026-12-02): every product transport that leaves the process is
routed or the parent claim is false. This suite proves, against real local stand-in
servers and the real boundary transport, one routed-against-refused pair per surface:

  secrets   OpenBao secret reads (`secret_manager_integration`), FTF-0901 `storage`:
            a refusal is the module's own `SecretBackendRefusedError` (a `SecretBackendError`
            kind, distinct from an unreachable backend), never retried, never answered from
            an environment value or a cache, content-free; and the API start-up check names
            the surface when the configured backend is not declared.
  review    Argilla, both the identity client and `review_mapping` (one transport),
            FTF-0901 `data`; its total deadline is kept through the boundary by the same
            watchdog as on the plain path.
  registry  the MLflow REST client.
  preview   the S3/MinIO metadata preview (`PreviewDestinationRefusedError`, never
            `SourceUnavailableError`).
  source    the REST/trace source, and the Postgres trace source refused before connect,
            then pinned to the declared endpoint's validated address (`hostaddr`).
  data      the platform database engine (`create_platform_engine`): refused at start with
            a content-free error naming the surface, pinned when declared.
  training  the base-artifact fetch of `training-job prepare`
            (`workers.training.training_job_prepare.prepare_job`, whose `fetch` default is the
            boundary-routed one and which `workers.training.__main__` calls with no fetch of
            its own): routed against refused through `prepare_job` itself, and refused through
            the live command (`workers.training.__main__.main`) with its fetch not substituted.

For each: routed -- the call reaches the stand-in through the boundary on that surface only;
refused -- nothing declared: the module's typed refusal, no request, exactly one boundary
refusal event on that surface. A sweep guard pins every outbound transport call site in
product code to the routed list or a named exclusion.

Criterion ids FTF-H027-P4C-B-<SURFACE>, FTF-H027-P4C-B-DEADLINE, FTF-H027-P4C-B-SWEEP.
Self-injected faults (FAULTS) must each turn it RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p4c_b.py
"""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
import psycopg  # noqa: E402
from packages.integrations.argilla import client as argilla  # noqa: E402
from packages.integrations.argilla import review_mapping  # noqa: E402
from packages.integrations.mlflow import client as mlflow  # noqa: E402
from packages.litellm_client import secret_manager_integration as secrets  # noqa: E402
from packages.security import boundary_database  # noqa: E402
from packages.security.outbound_guard import GuardedResponse, OutboundGuardError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402

from app.datasets import (  # noqa: E402
    database_api_trace_source_contract_and_fail_closed_validation as trace,
)
from app.datasets import s3_minio_source_validation_metadata_preview as preview  # noqa: E402
from app.services.storage_semantics_client import S3Credentials, S3Endpoint  # noqa: E402

FAILURES: list[str] = []
# `scripts/mutation_gate.py` edits the real modules in place and re-runs this file once per
# mutant; the self-injected faults below would race that and only repeat its work, so they
# step aside there (the FTF-0616-F1 / FTF-0617 precedent).
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")
        if os.environ.get("MUTATION_GATE_MUTANT") == "1":
            print(FAILURES[-1])
            sys.exit(1)


# -- one local stand-in for every HTTP service ------------------------------------------

_LIST_VERSIONS = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<ListVersionsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b"<IsTruncated>false</IsTruncated>"
    b"<Version><Key>tenants/t1/a.jsonl</Key><VersionId>v1</VersionId>"
    b"<IsLatest>true</IsLatest><LastModified>2026-01-01T00:00:00.000Z</LastModified>"
    b"<ETag>&quot;e&quot;</ETag><Size>3</Size></Version>"
    b"</ListVersionsResult>"
)


class _Server:
    requests = 0
    paths: list[str]
    content_types: list[tuple[str, str | None]]


def _stand_in() -> tuple[int, _Server]:
    state = _Server()
    state.paths = []
    state.content_types = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            state.requests += 1
            state.content_types.append((self.command, self.headers.get("Content-Type")))
            state.paths.append(self.path)
            if "drip" in self.path:
                # Each header byte inside the per-read timeout, the whole header phase not.
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                self.wfile.flush()
                for _ in range(40):
                    time.sleep(0.15)
                    try:
                        self.wfile.write(b"X")
                        self.wfile.flush()
                    except OSError:
                        return
                self.close_connection = True
                return
            ctype = "application/json"
            if "/data/" in self.path:  # OpenBao KV v2
                body = json.dumps(
                    {"data": {"data": {"api_key": "sk-test"}, "metadata": {"version": 1}}}
                ).encode()
            elif self.path.startswith("/api/v1/status"):
                body = b'{"version": "2.8.0"}'
            elif self.path.startswith("/api/v1/me/datasets"):
                body = b'{"items": []}'
            elif self.path.startswith("/api/2.0/mlflow/experiments/get-by-name"):
                body = b'{"experiment": {"experiment_id": "7", "lifecycle_stage": "active"}}'
            elif self.path.startswith("/bucket"):
                body, ctype = _LIST_VERSIONS, "application/xml"
            elif self.path.startswith("/traces"):
                body = b'{"records": [{"id": 1}], "next": null}'
            else:
                body = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        do_GET = _answer  # noqa: N815
        do_POST = _answer  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *_a: None  # type: ignore[method-assign]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


PORT, SERVER = _stand_in()
BASE = f"http://127.0.0.1:{PORT}"
EP = {"name": "svc", "scheme": "http", "host": "127.0.0.1", "port": PORT, "network": "127.0.0.1/32"}
POLICY = ConnectionPolicy(
    name="p4cb",
    allowed_schemes=frozenset({"http"}),
    allowed_ports=frozenset({PORT}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
)


def _boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c-b",
            "profile": "zero_egress",
            "deployment": {
                "account": "a",
                "cluster": "none",
                "network": "lo",
                "storage": "s",
                "region": "r",
                "operator_identities": ["op"],
            },
            "threat_model_exclusions": [
                "authorized_operator_access",
                "model_memorization",
                "privileged_host_compromise",
                "ciphertext_only_capture",
            ],
            "surfaces": surfaces,
        }
    )


class _ProcessBoundary:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


def _outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 -- the outcome under test
        return exc


# -- per-surface calls -----------------------------------------------------------------

SECRET_REF = "openbao://secret/factory/org1/api_key"
SECRETS = secrets.OpenBaoConfig(address=BASE, token="t")
_S3 = preview.S3MinioSourceConfig(
    endpoint=S3Endpoint(scheme="http", host="127.0.0.1", port=PORT),
    credentials=S3Credentials(access_key="ak", secret_key="sk"),
    bucket="bucket",
    tenant_key_prefix="tenants/t1/",
)
_REST = trace.RestTraceSourceConfig(
    base_url=f"{BASE}/traces",
    records_field="records",
    cursor_response_field="next",
    cursor_query_param="cursor",
)


def _secret_refused(r: Any) -> bool:
    return (
        type(r) is secrets.SecretBackendRefusedError
        and isinstance(r, secrets.SecretBackendError)
        and r.code == "secret_backend_not_permitted"
        and str(r) == "secret backend is not permitted by the private boundary"
    )


def _argilla_refused(r: Any) -> bool:
    return type(r) is argilla.ArgillaRejectedError and "denied by policy" in str(r)


def _mlflow_refused(r: Any) -> bool:
    return type(r) is mlflow.TrackingRejectedError and "denied by policy" in str(r)


def _preview_refused(r: Any) -> bool:
    return (
        type(r) is preview.PreviewDestinationRefusedError
        and not isinstance(r, preview.S3MinioSourceValidationError)
        and isinstance(r, OutboundPolicyError)
        and "bucket" not in str(r)
    )


def _source_refused(r: Any) -> bool:
    return (
        type(r) is trace.TraceSourceDestinationRefusedError
        and not isinstance(r, trace.SourceUnavailableError)
        and isinstance(r, OutboundPolicyError)
        and str(r) == "the source is not permitted by the connection policy or the private boundary"
    )


# (surface, label, call, is the module's typed refusal)
SURFACE_CALLS: list[tuple[str, str, Callable[[], Any], Callable[[Any], bool]]] = [
    (
        "secrets",
        "OpenBao secret read",
        lambda: secrets.resolve_secret_ref(SECRET_REF, config=SECRETS),
        _secret_refused,
    ),
    (
        "review",
        "Argilla identity client",
        lambda: argilla.ArgillaClient(BASE, POLICY, api_key="k").get_status(),
        _argilla_refused,
    ),
    (
        "review",
        "Argilla review mapping",
        lambda: review_mapping.ArgillaReviewApi(
            argilla.ArgillaTransport(BASE, POLICY, api_key="k")
        )._find_dataset("00000000-0000-4000-8000-000000000001", "d"),
        _argilla_refused,
    ),
    (
        "registry",
        "MLflow client",
        lambda: mlflow.MlflowClient(BASE, POLICY).get_or_create_experiment("exp"),
        _mlflow_refused,
    ),
    (
        "source",
        "S3/MinIO metadata preview",
        lambda: preview.validate_and_preview_s3_minio_source(_S3, policy=POLICY),
        _preview_refused,
    ),
    (
        "source",
        "REST/trace source",
        lambda: trace.validate_and_preview_rest_trace_source(_REST, policy=POLICY),
        _source_refused,
    ),
]


def test_surfaces() -> None:
    seen: list[str] = []
    real_open = pb.open_boundary_stream

    def counting(*args: Any, **kwargs: Any) -> Any:
        seen.append(str(args[1]))
        return real_open(*args, **kwargs)

    pb.open_boundary_stream = counting
    try:
        for surface, label, call, refused_by in SURFACE_CALLS:
            cid = f"FTF-H027-P4C-B-{surface.upper()}"
            with _ProcessBoundary(_boundary(**{surface: [EP]})):
                before_req, before_seen = SERVER.requests, len(seen)
                routed = _outcome(call)
            check(
                cid,
                f"{label}: declared on {surface}, it reaches the service through the boundary "
                f"on {surface} only, and is not refused ({routed!r})",
                SERVER.requests > before_req
                and len(seen) > before_seen
                and set(seen[before_seen:]) == {surface}
                and not refused_by(routed)
                and not isinstance(routed, OutboundPolicyError | pb.PrivacyBoundaryError),
            )
            other = "data" if surface != "data" else "review"
            for what, boundary in (
                ("nothing declared", _boundary()),
                (f"declared only on {other}", _boundary(**{other: [EP]})),
            ):
                with _ProcessBoundary(boundary):
                    before = SERVER.requests
                    events_before = len(pb.refusal_events())
                    refused = _outcome(call)
                    events = pb.refusal_events()[events_before:]
                check(
                    cid,
                    f"{label}: {what} is the module's typed refusal with no request "
                    f"({refused!r})",
                    refused_by(refused) and SERVER.requests == before,
                )
                check(
                    cid,
                    f"{label}: {what} records exactly one refusal event on {surface} -- one "
                    f"attempt, never retried ({events})",
                    len(events) == 1 and events[0][0] == surface,
                )
            with _ProcessBoundary(None):
                before = SERVER.requests
                plain = _outcome(call)
            check(
                cid,
                f"{label}: with no boundary the plain transport still reaches the service "
                f"({plain!r})",
                SERVER.requests > before and not refused_by(plain),
            )
    finally:
        pb.open_boundary_stream = real_open


def test_module_half_of_the_gate() -> None:
    """With the boundary module already loaded and a boundary cached for the process, a call
    is decided by that boundary even if SOVRA_PRIVATE_BOUNDARY is no longer in the
    environment: refused with no request (the module half of every lazy gate)."""
    for surface, label, call, refused_by in SURFACE_CALLS:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME["boundary"] = _boundary()
        try:
            before = SERVER.requests
            refused = _outcome(call)
        finally:
            pb._RUNTIME.clear()
        check(
            f"FTF-H027-P4C-B-{surface.upper()}",
            f"{label}: boundary module loaded and a boundary cached, no variable: refused with "
            f"no request ({refused!r})",
            refused_by(refused) and SERVER.requests == before,
        )


def test_secrets_never_fall_back() -> None:
    cid = "FTF-H027-P4C-B-SECRETS"
    os.environ["SOVRA_SECRET_FACTORY_ORG1_API_KEY"] = "sk-from-env"
    try:
        with _ProcessBoundary(_boundary(secrets=[EP])):
            first = _outcome(lambda: secrets.resolve_secret_ref(SECRET_REF, config=SECRETS))
        with _ProcessBoundary(_boundary()):
            second = _outcome(lambda: secrets.resolve_secret_ref(SECRET_REF, config=SECRETS))
    finally:
        os.environ.pop("SOVRA_SECRET_FACTORY_ORG1_API_KEY", None)
    check(
        cid,
        "a refused read after a successful one is still refused: no cache, no environment "
        f"value ({first!r}, {second!r})",
        first == "sk-test" and _secret_refused(second),
    )
    text = str(second)
    check(
        cid,
        "the refusal names no address, port, mount, path or reference",
        all(part not in text for part in ("127.0.0.1", str(PORT), "factory", "org1", "openbao:")),
    )
    unreachable = secrets.OpenBaoConfig(address="http://127.0.0.1:9", token="t")
    endpoint = {**EP, "port": 9}
    with _ProcessBoundary(_boundary(secrets=[endpoint])):
        down = _outcome(lambda: secrets.resolve_secret_ref(SECRET_REF, config=unreachable))
    check(
        cid,
        f"an unreachable declared backend stays a backend failure, not a refusal ({down!r})",
        type(down) is secrets.SecretBackendError,
    )


def test_secret_startup() -> None:
    cid = "FTF-H027-P4C-B-SECRETS"
    declared = _boundary(secrets=[EP])
    check(
        cid,
        "a declared backend passes the start-up check",
        _outcome(lambda: secrets.require_secret_backend_in_boundary(BASE, declared)) is None,
    )
    check(
        cid,
        "no boundary, or no backend configured, checks nothing",
        _outcome(lambda: secrets.require_secret_backend_in_boundary(BASE, None)) is None
        and _outcome(lambda: secrets.require_secret_backend_in_boundary(None, declared)) is None,
    )
    for label, boundary, address in (
        ("nothing declared", _boundary(), BASE),
        ("declared only on gateway", _boundary(gateway=[EP]), BASE),
        ("a different port", declared, "http://127.0.0.1:1"),
        (
            "the default port left implicit",
            _boundary(secrets=[{**EP, "port": 80}]),
            "http://127.0.0.1",
        ),
    ):
        exc = _outcome(partial(secrets.require_secret_backend_in_boundary, address, boundary))
        check(
            cid,
            f"start-up refuses {label}, naming the surface and nothing else ({exc!r})",
            type(exc) is secrets.SecretBackendNotPermittedError
            and "secrets surface" in str(exc)
            and "127.0.0.1" not in str(exc),
        )
    main_source = (ROOT / "apps" / "api" / "app" / "main.py").read_text(encoding="utf-8")
    call = 'require_secret_backend_in_boundary(os.environ.get("SOVRA_OPENBAO_ADDR"), boundary)'
    check(
        cid,
        "create_app runs the check on the loaded boundary, before any engine is created",
        call in main_source
        and main_source.index("boundary = runtime_private_boundary()") < main_source.index(call)
        and main_source.index(call) < main_source.index("create_platform_engine("),
    )


def test_postgres_source() -> None:
    cid = "FTF-H027-P4C-B-SOURCE"
    pg = {
        "name": "pg",
        "scheme": "tcp",
        "host": "127.0.0.1",
        "port": 5432,
        "network": "127.0.0.1/32",
    }
    config = trace.PostgresSourceConfig(
        conninfo="host=127.0.0.1 port=5432 dbname=d user=u",
        schema="s",
        table="t",
        columns=("c",),
        stable_key_column="c",
    )
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Stop(Exception):
        pass

    def connect(conninfo: str, **kwargs: Any) -> Any:
        calls.append((conninfo, kwargs))
        raise _Stop()

    def run(conf: Any = config) -> Any:
        return _outcome(lambda: trace.validate_and_preview_postgres_source(conf, connect=connect))

    for label, boundary, conninfo in (
        ("nothing declared", _boundary(), config.conninfo),
        ("declared only on data", _boundary(data=[pg]), config.conninfo),
        ("a socket path", _boundary(source=[pg]), "host=/var/run/postgresql dbname=d"),
        ("a host list", _boundary(source=[pg]), "host=127.0.0.1,10.0.0.1 port=5432,5432"),
        ("an address of its own", _boundary(source=[pg]), f"{config.conninfo} hostaddr=10.0.0.1"),
        ("the default port", _boundary(source=[{**pg, "port": 6000}]), "host=127.0.0.1"),
        ("another port", _boundary(source=[pg]), "host=127.0.0.1 port=5433 dbname=d"),
        ("a service of its own", _boundary(source=[pg]), f"{config.conninfo} service=elsewhere"),
    ):
        calls.clear()
        with _ProcessBoundary(boundary):
            events_before = len(pb.refusal_events())
            refused = run(trace.PostgresSourceConfig(**{**config.__dict__, "conninfo": conninfo}))
            events = pb.refusal_events()[events_before:]
        check(
            cid,
            f"Postgres source, {label}: refused before connect, content-free ({refused!r})",
            _source_refused(refused) and calls == [],
        )
        check(
            cid,
            f"Postgres source, {label}: one refusal event on source ({events})",
            len(events) == 1 and events[0][0] == "source",
        )
    calls.clear()
    with _ProcessBoundary(_boundary(source=[pg])):
        routed = run()
    check(
        cid,
        f"Postgres source declared on source: the driver is pinned to the validated address "
        f"({calls})",
        isinstance(routed, _Stop)
        and calls
        == [(config.conninfo, {"autocommit": False, "hostaddr": "127.0.0.1", "port": "5432"})],
    )
    calls.clear()
    on_6000 = "host=127.0.0.1 port=6000 dbname=d"
    with _ProcessBoundary(_boundary(source=[{**pg, "port": 6000}])):
        run(trace.PostgresSourceConfig(**{**config.__dict__, "conninfo": on_6000}))
    check(
        cid,
        f"a source declared on a non-default port is pinned to that port ({calls})",
        calls == [(on_6000, {"autocommit": False, "hostaddr": "127.0.0.1", "port": "6000"})],
    )
    calls.clear()
    bare = "host=127.0.0.1 dbname=d user=u"
    os.environ["PGPORT"] = "6000"
    try:
        with _ProcessBoundary(_boundary(source=[pg])):
            run(trace.PostgresSourceConfig(**{**config.__dict__, "conninfo": bare}))
    finally:
        os.environ.pop("PGPORT", None)
    check(
        cid,
        f"a conninfo naming no port is pinned to the declared default port, never to libpq's "
        f"PGPORT ({calls})",
        calls == [(bare, {"autocommit": False, "hostaddr": "127.0.0.1", "port": "5432"})],
    )
    calls.clear()
    with _ProcessBoundary(_boundary(source=[{**pg, "host": "db.invalid"}])):
        down = run(
            trace.PostgresSourceConfig(
                **{**config.__dict__, "conninfo": "host=db.invalid port=5432 dbname=d"}
            )
        )
    check(
        cid,
        f"a declared source that does not resolve is SourceUnavailableError (an outage, not a "
        f"refusal), before connect ({down!r})",
        type(down) is trace.SourceUnavailableError and calls == [],
    )
    calls.clear()
    with _ProcessBoundary(None):
        run()
    check(
        cid,
        "with no boundary the driver is called exactly as before",
        calls == [(config.conninfo, {"autocommit": False})],
    )


def test_platform_database() -> None:
    cid = "FTF-H027-P4C-B-DATA"
    pg = {
        "name": "pg",
        "scheme": "tcp",
        "host": "127.0.0.1",
        "port": 5432,
        "network": "127.0.0.1/32",
    }
    url = "postgresql+psycopg://app:pw@127.0.0.1:5432/sovra"
    args = boundary_database.platform_database_connect_args
    with _ProcessBoundary(_boundary(data=[pg])):
        pinned = _outcome(lambda: args(url))
        engine = boundary_database.create_platform_engine(url)
        creator_args = engine.dialect.create_connect_args(engine.url)
        engine.dispose()
    check(
        cid,
        f"declared on data: pinned to address and port ({pinned!r})",
        pinned == {"hostaddr": "127.0.0.1", "port": 5432},
    )
    with _ProcessBoundary(_boundary(data=[pg])):
        kwargs_seen: dict[str, Any] = {}
        real = boundary_database.create_engine

        def recording(u: str, **kw: Any) -> Any:
            kwargs_seen.update(kw)
            return real(u, **kw)

        boundary_database.create_engine = recording  # type: ignore[assignment]
        try:
            boundary_database.create_platform_engine(url, connect_args={"connect_timeout": 3})
        finally:
            boundary_database.create_engine = real
    check(
        cid,
        f"the engine gets the pin merged into its own connect_args ({kwargs_seen})",
        kwargs_seen.get("connect_args")
        == {"connect_timeout": 3, "hostaddr": "127.0.0.1", "port": 5432}
        and creator_args is not None,
    )
    for label, boundary, candidate in (
        ("nothing declared", _boundary(), url),
        ("declared only on source", _boundary(source=[pg]), url),
        ("another port", _boundary(data=[pg]), url.replace(":5432", ":5433")),
        ("an address of its own", _boundary(data=[pg]), f"{url}?hostaddr=10.0.0.1"),
        ("a host in the query", _boundary(data=[pg]), f"{url}?host=10.0.0.1"),
        ("a port in the query", _boundary(data=[pg]), f"{url}?port=5433"),
        ("a service in the query", _boundary(data=[pg]), f"{url}?service=elsewhere"),
        ("a host list", _boundary(data=[pg]), url.replace("127.0.0.1:5432", "127.0.0.1,10.0.0.1")),
        ("another backend", _boundary(data=[pg]), "mysql://app@127.0.0.1:5432/x"),
        (
            "a host list with ports",
            _boundary(data=[pg]),
            url.replace("127.0.0.1:5432", "127.0.0.1:5432,10.0.0.1:5432"),
        ),
        (
            "a driver that takes no hostaddr",
            _boundary(data=[pg]),
            url.replace("+psycopg", "+asyncpg"),
        ),
        ("libpq's default driver", _boundary(data=[pg]), url.replace("+psycopg", "")),
        ("an unparseable URL", _boundary(data=[pg]), "::not a url::"),
    ):
        with _ProcessBoundary(boundary):
            events_before = len(pb.refusal_events())
            exc = _outcome(partial(args, candidate))
            events = pb.refusal_events()[events_before:]
        check(
            cid,
            f"{label}: refused at start, content-free, naming the surface ({exc!r})",
            type(exc) is boundary_database.PlatformDatabaseNotPermittedError
            and "data surface" in str(exc)
            and all(p not in str(exc) for p in ("127.0.0.1", "app", "pw", "sovra")),
        )
        check(
            cid,
            f"{label}: one refusal event on data ({events})",
            len(events) == 1 and events[0][0] == "data",
        )
    with _ProcessBoundary(_boundary(data=[{**pg, "host": "db.invalid"}])):
        down = _outcome(lambda: args("postgresql+psycopg://app@db.invalid:5432/x"))
    check(
        cid,
        f"a declared database that does not resolve is an outage, not a refusal ({down!r})",
        type(down) is boundary_database.PlatformDatabaseUnreachableError,
    )
    with _ProcessBoundary(_boundary()):
        local = _outcome(lambda: args("sqlite:///tmp/x.db"))
    os.environ["PGPORT"] = "6000"
    try:
        with _ProcessBoundary(_boundary(data=[pg])):
            portless = _outcome(lambda: args("postgresql+psycopg://app@127.0.0.1/sovra"))
        with _ProcessBoundary(_boundary(data=[{**pg, "port": 6000}])):
            on_6000 = _outcome(lambda: args("postgresql+psycopg://app@127.0.0.1:6000/sovra"))
    finally:
        os.environ.pop("PGPORT", None)
    with _ProcessBoundary(None):
        plain = _outcome(lambda: args(url))
    check(
        cid,
        "a SQLite file and the no-boundary path are unchanged",
        local == {} and plain == {},
    )
    check(
        cid,
        f"a URL naming no port is checked and pinned at the default port, never libpq's "
        f"PGPORT ({portless!r})",
        portless == {"hostaddr": "127.0.0.1", "port": 5432}
        and on_6000 == {"hostaddr": "127.0.0.1", "port": 6000},
    )
    sites = {
        # FTF-LOOP-2-T: the API engine also bounds a lock wait (lock_timeout, its own options).
        "apps/api/app/main.py": (
            "create_platform_engine(app_settings.database_url, connect_args=api_connect)"
        ),
        "apps/api/app/auth/membership_admin_cli.py": "create_platform_engine(database_url)",
        "apps/api/app/datasets/upload_sweeper.py": "create_platform_engine(database_url)",
        "workers/training/compute_estimate_binding.py": "create_platform_engine(url)",
        "workers/training/device_lease_binding.py": "create_platform_engine(url)",
        "workers/training/auto_input_recording.py": "create_platform_engine(url)",
        "workers/training/reconciliation_binding.py": "create_platform_engine(url)",
        # FTF-0802-F1 (A4): the heartbeat stores also bound connect and statement time.
        "workers/training/heartbeat_binding.py": (
            "create_platform_engine(url, connect_args=STORE_CONNECT_ARGS)"
        ),
        "workers/deploy/serving_store_binding.py": "create_platform_engine(url)",
        "workers/evaluation/__main__.py": "create_platform_engine(url, poolclass=NullPool)",
        "apps/api/alembic/env.py": (
            'connect_args=platform_database_connect_args(configuration["sqlalchemy.url"])'
        ),
    }
    import inspect

    from workers.training import __main__ as training_cli
    from workers.training import base_artifact_loading, training_job_prepare

    check(
        "FTF-H027-P4C-B-TRAINING",
        "`training-job prepare` fetches its base artifact through the boundary-routed default, "
        "never a raw override of prepare_training_job's",
        inspect.signature(training_job_prepare.prepare_job).parameters["fetch"].default
        is base_artifact_loading._fetch_in_boundary,
    )
    check(
        "FTF-H027-P4C-B-TRAINING",
        "the `training-job prepare` entry point passes no fetch of its own in production "
        f"(ARTIFACT_FETCH={training_cli.ARTIFACT_FETCH!r}): prepare_job's default is the fetch",
        training_cli.ARTIFACT_FETCH is None,
    )
    for path, call in sites.items():
        check(
            cid,
            f"{path} opens the platform database through create_platform_engine",
            call in (ROOT / path).read_text(encoding="utf-8"),
        )


def test_deadline_through_boundary() -> None:
    cid = "FTF-H027-P4C-B-DEADLINE"
    url = f"{BASE}/drip"
    for label, boundary in (("plain path", None), ("boundary", _boundary(review=[EP]))):
        with _ProcessBoundary(boundary):
            started = time.monotonic()
            exc = _outcome(
                lambda: pb.guarded_stream_fetch_in_boundary(
                    url, POLICY, surface="review", method="GET", timeout=2.0, deadline=0.8
                )
            )
            elapsed = time.monotonic() - started
        check(
            cid,
            f"{label}: a header phase dripping past the total deadline fails at the deadline "
            f"as a transport failure ({exc!r}, {elapsed:.2f}s)",
            isinstance(exc, OutboundGuardError) and elapsed < 2.0,
        )
    with _ProcessBoundary(_boundary(review=[EP])):
        started = time.monotonic()
        exc = _outcome(
            lambda: argilla.ArgillaTransport(BASE, POLICY, timeout=0.8).call("GET", "/../drip")
        )
        elapsed = time.monotonic() - started
    check(
        cid,
        f"Argilla through the boundary keeps its one total deadline ({exc!r}, {elapsed:.2f}s)",
        type(exc) is argilla.ArgillaUnavailableError and elapsed < 2.0,
    )
    for bad in (0, -1.0, float("nan"), True):
        with _ProcessBoundary(_boundary(review=[EP])):
            before = SERVER.requests
            exc = _outcome(
                partial(
                    pb.guarded_stream_fetch_in_boundary,
                    f"{BASE}/api/v1/status",
                    POLICY,
                    surface="review",
                    method="GET",
                    deadline=bad,
                )
            )
        check(
            cid,
            f"a malformed deadline ({bad!r}) is the plain path's error, before any socket",
            type(exc) is OutboundGuardError and SERVER.requests == before,
        )
    with _ProcessBoundary(_boundary(review=[EP])):
        stream = pb.guarded_stream_fetch_in_boundary(
            f"{BASE}/api/v1/status", POLICY, surface="review", method="GET", deadline=5.0
        )
        with stream:
            body = stream.read_chunk(4096)
        time.sleep(0.1)
    check(
        cid,
        "a call inside its deadline completes, and the timer never fires afterwards",
        stream.status == 200 and body == b'{"version": "2.8.0"}',
    )


# -- a training run's base-artifact fetch on `training` --------------------------------------


def test_training_job_prepare() -> None:
    """Control-plane ruling: routed against refused through the stage that receives the fetch
    default itself, not only through `prepare_training_job`. That stage is `training-job
    prepare` (`training_job_prepare.prepare_job`, reached from `workers.training.__main__`).

    Two halves, neither substituting the fetch:

      - `prepare_job` with its own default fetch and a connection policy that admits the
        stand-in store: routed on `training` only when declared, refused when not. (Since
        FTF-R003-P5c the command derives that policy itself from the declared endpoint;
        routed through the command with no policy given is tests/tasks/test_ftf_r003_p5c.py.)
      - the live command (`workers.training.__main__.main`, `ARTIFACT_FETCH` left at None)
        against a store its default policy accepts by shape (https, port 443): with the
        store outside the boundary it ends BLOCKED `artifact_location_denied`, refused by the
        boundary on `training` before any socket.
    """
    import io
    import tempfile
    import uuid

    sys.path.insert(0, str(ROOT / "tests" / "tasks"))
    import ftf_r003_live as live
    import test_ftf_0706 as t6
    from workers.training import __main__ as cli
    from workers.training import training_job_prepare as tp
    from workers.training.object_store_probe import ENV_VARS

    from app.artifacts.private_s3_artifact_resolver import PrivateS3ConnectionConfig

    cid = "FTF-H027-P4C-B-TRAINING"
    case = t6.build_case()
    # `--device cpu` takes fp32 LoRA only; the fetch happens before anything needs a GPU.
    config = t6.rehash(
        case.config, lambda doc: doc["precision"].__setitem__("compute_dtype", "fp32")
    )
    connection = PrivateS3ConnectionConfig(
        endpoint=S3Endpoint(scheme="http", host="127.0.0.1", port=PORT),
        credentials=S3Credentials(access_key="worker", secret_key="worker-secret"),
        expected_bucket=t6.BUCKET,
        tenant_key_prefix=t6.TENANT,
    )

    class Source:
        """The stored job (`JOB_SOURCE`): the fixture's verified config and artifact row."""

        def resolve(self, project_id: uuid.UUID, experiment_id: uuid.UUID) -> Any:
            return tp.JobInputs(
                config=config,
                artifact=case.artifact,
                mount=lambda data_dir: data_dir.mkdir(mode=0o700),
                splits_of=lambda _mounted: (),
            )

    roots: list[Path] = []

    def workspace() -> Path:
        roots.append(Path(tempfile.mkdtemp(prefix="p4cb-train-")))
        return roots[-1]

    def run() -> Any:
        request = tp.PrepareRequest(
            organization_id=uuid.UUID(live.ORG),
            project_id=live.PROJECT,
            experiment_id=live.EXPERIMENT,
            job_id=live.JOB,
            lease_id=live.LEASE,
            holder_ref=live.HOLDER,
            worker_id=live.WORKER,
            workspace_root=workspace(),
            device="cpu",
        )
        # No `fetch=`: prepare_job's own default is under test.
        with live.bounded("prepare_job"):
            return _outcome(
                lambda: tp.prepare_job(
                    request,
                    server_key=live.KEY,
                    store=live.Store(),
                    source=Source,
                    connection=lambda: connection,
                    leased_device_uuid=lambda: live.DEVICE_UUID,
                    profiles=lambda: None,
                    policy=POLICY,
                )
            )

    def command(endpoint: dict[str, Any]) -> tuple[int, dict[str, Any], list[Any]]:
        """`training-job prepare` through `main`, every seam but the fetch standing in:
        `ARTIFACT_FETCH` stays None, as in production."""
        store = live.Store()
        lease_rows = types.SimpleNamespace(
            get=lambda _id: types.SimpleNamespace(device_uuid=live.DEVICE_UUID)
        )
        patches: dict[str, Any] = {
            "BYOC_IDENTITY_KEY": lambda environ: live.KEY,
            "HEARTBEAT_STORE": lambda environ, org, server_key: store,
            "LEASE_STORE": lambda environ, org: lease_rows,
            "HARDWARE_PROFILES": lambda environ, org: None,
            "JOB_SOURCE": lambda environ, org: Source(),
        }
        flags = {
            "--organization-id": live.ORG,
            "--project-id": live.PROJECT,
            "--experiment-id": live.EXPERIMENT,
            "--job-id": live.JOB,
            "--lease-id": live.LEASE,
            "--holder-ref": live.HOLDER,
            "--worker-id": live.WORKER,
            "--artifact-bucket": t6.BUCKET,
            "--tenant-key-prefix": t6.TENANT,
            "--device": "cpu",
            "--work-dir": str(workspace()),
        }
        argv = ["training-job", "prepare"] + [x for pair in flags.items() for x in pair]
        values = {
            "scheme": str(endpoint["scheme"]),
            "host": str(endpoint["host"]),
            "port": str(endpoint["port"]),
            "region": "us-east-1",
            "access_key": "worker",
            "secret_key": "worker-secret",
        }
        env = {ENV_VARS[name]: value for name, value in values.items()}
        saved = {name: getattr(cli, name) for name in patches}
        out, err = io.StringIO(), io.StringIO()
        fetch_seam = cli.ARTIFACT_FETCH
        try:
            for name, value in patches.items():
                setattr(cli, name, value)
            guard = live.bounded("training-job prepare")
            with guard, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(argv, env=env)
        finally:
            for name, value in saved.items():
                setattr(cli, name, value)
        text = out.getvalue().strip()
        printed = json.loads(text) if text else {"stderr": err.getvalue()}
        return code, printed, [fetch_seam, store.beats]

    seen: list[str] = []
    real_open = pb.open_boundary_stream

    def counting(*args: Any, **kwargs: Any) -> Any:
        seen.append(str(args[1]))
        return real_open(*args, **kwargs)

    pb.open_boundary_stream = counting
    try:
        with _ProcessBoundary(_boundary(training=[EP])):
            before_req, before_seen = SERVER.requests, len(seen)
            routed = run()
        check(
            cid,
            f"declared on training: prepare_job's default fetch reaches the store through "
            f"the boundary on training only ({routed!r})",
            SERVER.requests > before_req
            and set(seen[before_seen:]) == {"training"}
            and type(routed) is tp.PrepareOutcome
            and routed.code != "artifact_location_denied",
        )
        for label, boundary in (
            ("nothing declared", _boundary()),
            ("declared only on data", _boundary(data=[EP])),
        ):
            with _ProcessBoundary(boundary):
                before = SERVER.requests
                events_before = len(pb.refusal_events())
                refused = run()
                events = pb.refusal_events()[events_before:]
            check(
                cid,
                f"{label}: prepare fails closed as artifact_location_denied with no request, "
                f"one refusal event on training and no job directory left ({refused!r}, "
                f"{events})",
                type(refused) is tp.PrepareOutcome
                and (refused.status, refused.code, refused.reason)
                == ("BLOCKED", "artifact_location_denied", "outside_the_connection_policy")
                and SERVER.requests == before
                and len(events) == 1
                and events[0][0] == "training"
                and list(roots[-1].iterdir()) == [],
            )
        # The live command, its fetch not substituted. Its default connection policy takes an
        # https store on 443, so that is the store named; nothing is ever sent to it.
        remote = {
            "name": "store",
            "scheme": "https",
            "host": "127.0.0.1",
            "port": 443,
            "network": "127.0.0.1/32",
        }
        connects: list[Any] = []
        real_connect = socket.socket.connect

        def recording(sock: socket.socket, address: Any) -> Any:
            connects.append(address)
            return real_connect(sock, address)

        for label, boundary in (
            ("nothing declared", _boundary()),
            ("declared only on data", _boundary(data=[remote])),
        ):
            connects.clear()
            with _ProcessBoundary(boundary):
                before, before_seen = SERVER.requests, len(seen)
                events_before = len(pb.refusal_events())
                socket.socket.connect = recording  # type: ignore[method-assign,assignment]
                try:
                    exit_code, printed, (fetch_seam, beats) = command(remote)
                finally:
                    socket.socket.connect = real_connect  # type: ignore[method-assign]
                events = pb.refusal_events()[events_before:]
            check(
                cid,
                f"{label}: the live `training-job prepare` command, its fetch left at the "
                f"production default, ends BLOCKED artifact_location_denied (exit "
                f"{exit_code}, {printed}), refused by the boundary on training ({events}, "
                f"{seen[before_seen:]}) before any socket ({connects}) or beat",
                fetch_seam is None
                and exit_code == cli.EXIT_BLOCKED
                and printed
                == {
                    "status": "BLOCKED",
                    "code": "artifact_location_denied",
                    "reason": "outside_the_connection_policy",
                }
                and set(seen[before_seen:]) == {"training"}
                and len(events) == 1
                and events[0][0] == "training"
                and connects == []
                and SERVER.requests == before
                and beats == []
                and list(roots[-1].iterdir()) == [],
            )
    finally:
        pb.open_boundary_stream = real_open


# Raw transports that must never be handed around as a value (a parameter default or a call
# argument) where a boundary-routed helper exists: passing one silently replaces the routed
# default of whatever receives it (the finding on the training stage, now `prepare_job`).
_RAW_VALUES = {"guarded_fetch", "guarded_stream_fetch", "urlopen"}


def test_raw_transport_not_passed() -> None:
    cid = "FTF-H027-P4C-B-SWEEP"
    found: list[tuple[str, int, str]] = []
    for top in ("apps", "workers", "packages"):
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or "/node_modules/" in rel or rel in SWEEP_EXCLUDED_MODULES:
                continue
            values: list[ast.expr] = []
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                    values += [d for d in node.args.defaults + node.args.kw_defaults if d]
                elif isinstance(node, ast.Call):
                    values += list(node.args) + [k.value for k in node.keywords]
            for value in values:
                name = (
                    value.id
                    if isinstance(value, ast.Name)
                    else value.attr
                    if isinstance(value, ast.Attribute)
                    else None
                )
                if name in _RAW_VALUES:
                    found.append((rel, value.lineno, str(name)))
    check(
        cid,
        "no product module passes a raw transport as a parameter default or call argument "
        f"outside the named exclusions: {found}",
        not found,
    )


# -- the environment half of every lazy gate ----------------------------------------------

_POLICY_CODE = (
    "import ipaddress\n"
    "from packages.security.url_policy import ConnectionPolicy\n"
    "POLICY = ConnectionPolicy(name='p4cb', allowed_schemes=frozenset({'http'}), "
    "allowed_ports=frozenset({%d}), "
    "explicit_private_allowlist=(ipaddress.ip_network('127.0.0.1/32'),))\n"
)

# (module label, setup + call code, the refusal's class name). Each runs in a fresh process
# with SOVRA_PRIVATE_BOUNDARY naming a manifest that declares nothing, and imports only the
# module under test before the call -- so for every lazily gated module the variable alone
# is what routes it. (The preview loads the boundary module itself and has no lazy gate.)
ENV_GATE_CALLS: list[tuple[str, str, str]] = [
    (
        "secret manager",
        "from packages.litellm_client import secret_manager_integration as m\n"
        "call = lambda: m.resolve_secret_ref('openbao://secret/f/o/k', "
        "config=m.OpenBaoConfig(address=BASE, token='t'))",
        "SecretBackendRefusedError",
    ),
    (
        "Argilla client",
        "from packages.integrations.argilla import client as m\n"
        "call = lambda: m.ArgillaClient(BASE, POLICY, api_key='k').get_status()",
        "ArgillaRejectedError",
    ),
    (
        "MLflow client",
        "from packages.integrations.mlflow import client as m\n"
        "call = lambda: m.MlflowClient(BASE, POLICY).get_or_create_experiment('e')",
        "TrackingRejectedError",
    ),
    (
        "S3/MinIO preview",
        "from app.datasets import s3_minio_source_validation_metadata_preview as m\n"
        "from app.services.storage_semantics_client import S3Credentials, S3Endpoint\n"
        "cfg = m.S3MinioSourceConfig(endpoint=S3Endpoint(scheme='http', host='127.0.0.1', "
        "port=PORT), credentials=S3Credentials(access_key='a', secret_key='s'), "
        "bucket='bucket', tenant_key_prefix='tenants/t1/')\n"
        "call = lambda: m.validate_and_preview_s3_minio_source(cfg, policy=POLICY)",
        "PreviewDestinationRefusedError",
    ),
    (
        "REST/trace source",
        "from app.datasets import "
        "database_api_trace_source_contract_and_fail_closed_validation as m\n"
        "cfg = m.RestTraceSourceConfig(base_url=BASE + '/traces', records_field='records', "
        "cursor_response_field='next', cursor_query_param='cursor')\n"
        "call = lambda: m.validate_and_preview_rest_trace_source(cfg, policy=POLICY)",
        "TraceSourceDestinationRefusedError",
    ),
    (
        "Postgres trace source",
        "from app.datasets import "
        "database_api_trace_source_contract_and_fail_closed_validation as m\n"
        "call = lambda: m.postgres_source_pin('host=127.0.0.1 port=%d dbname=d' % PORT)",
        "TraceSourceDestinationRefusedError",
    ),
    (
        "platform database",
        "from packages.security import boundary_database as m\n"
        "call = lambda: m.platform_database_connect_args("
        "'postgresql+psycopg://u@127.0.0.1:%d/d' % PORT)",
        "PlatformDatabaseNotPermittedError",
    ),
]


def test_env_gate() -> None:
    import tempfile

    import yaml

    cid = "FTF-H027-P4C-B-GATE"
    committed = ROOT / "infra" / "policies" / "private_data_plane.yaml"
    document = yaml.safe_load(committed.read_text(encoding="utf-8"))
    document["surfaces"] = {name: [] for name in document["surfaces"]}
    manifest = Path(tempfile.mkdtemp(prefix="p4cb-gate-")) / "boundary.yaml"
    manifest.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    for label, code, refusal in ENV_GATE_CALLS:
        script = (
            "import json, sys\n"
            f"sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'apps' / 'api')!r}]\n"
            f"PORT = {PORT}\nBASE = {BASE!r}\n" + _POLICY_CODE % PORT + code + "\n"
            "loaded = 'packages.security.privacy_boundary' in sys.modules\n"
            "try:\n    call()\n    outcome = 'answered'\n"
            "except Exception as exc:  # noqa: BLE001\n    outcome = type(exc).__name__\n"
            "after = 'packages.security.privacy_boundary' in sys.modules\n"
            "print(json.dumps({'loaded': loaded, 'after': after, 'outcome': outcome}))\n"
        )
        plain_env = {k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"}
        own_import = label == "S3/MinIO preview"
        plain = subprocess.run(
            [sys.executable, "-c", script],
            env=plain_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        plain_lines = [ln for ln in plain.stdout.splitlines() if ln.startswith("{")]
        plain_result = json.loads(plain_lines[-1]) if plain_lines else {}
        check(
            cid,
            f"{label}: with no SOVRA_PRIVATE_BOUNDARY the call is not refused and the boundary "
            f"module is never imported ({plain_result or plain.stderr[-400:]})",
            plain_result.get("outcome") not in (None, refusal)
            and plain_result.get("after") is own_import,
        )
        env = {**plain_env, "SOVRA_PRIVATE_BOUNDARY": str(manifest)}
        before = SERVER.requests
        proc = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120
        )
        lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("{")]
        result = json.loads(lines[-1]) if lines else {}
        check(
            cid,
            f"{label}: with only SOVRA_PRIVATE_BOUNDARY set and the boundary module not yet "
            f"loaded, an undeclared destination is refused with no request "
            f"({result or proc.stderr[-400:]})",
            result.get("loaded") is (label == "S3/MinIO preview")
            and result.get("outcome") == refusal
            and SERVER.requests == before,
        )


# Boundary surfaces with no product transport routed on them yet, each with its reason. Every
# other surface must be named by the zero-egress report's `private_boundary_enforced` probe,
# so a surface added to BOUNDARY_SURFACES cannot go unclassified (the 0909 evidence lines).
NOT_YET_ROUTED = {
    "embedding": "no product embedding transport exists yet",
}


def test_evidence_surfaces() -> None:
    from packages.security import zero_egress_qualification_report as zeq

    probe = zeq.PROBES["private_boundary_enforced"]
    listed = set(probe.surfaces)
    expected = set(pb.BOUNDARY_SURFACES) - set(NOT_YET_ROUTED)
    check(
        "FTF-H027-P4C-B-EVIDENCE",
        "the zero-egress report's private_boundary_enforced probe names every routed boundary "
        f"surface and only those (missing {sorted(expected - listed)}, extra "
        f"{sorted(listed - expected)})",
        listed == expected and set(NOT_YET_ROUTED) <= set(pb.BOUNDARY_SURFACES),
    )


# -- the routed entry points' own contracts (mutation gate, FTF-H027-P4c-B) -------------------


def test_bindings_and_entry_points() -> None:
    """Every platform-engine entry point refuses a missing database URL by name, and keeps its
    own arguments (request id, session options) when its engine is created through the
    boundary pin; malformed boundary inputs are typed refusals, never a crash."""
    import argparse
    import uuid

    from workers.deploy import serving_store_binding
    from workers.training import (
        auto_input_recording,
        compute_estimate_binding,
        device_lease_binding,
        heartbeat_binding,
        reconciliation_binding,
    )

    from app.compute import lease_heartbeat_store

    cid = "FTF-H027-P4C-B-DATA"
    pg = {
        "name": "pg",
        "scheme": "tcp",
        "host": "127.0.0.1",
        "port": 5432,
        "network": "127.0.0.1/32",
    }
    url = "postgresql+psycopg://app@127.0.0.1:5432/sovra"
    org = uuid.uuid4()
    classes: dict[str, Any] = {
        "device lease store": device_lease_binding.SqlLeaseStore,
        "job lease store": device_lease_binding.SqlJobLeaseStore,
        "reconciliation store": reconciliation_binding.SqlReconciliationStore,
        "serving store": serving_store_binding.SqlServingStore,
        "heartbeat store": heartbeat_binding.SqlHeartbeatStore,
    }
    factories = {
        "compute estimate": compute_estimate_binding.session_factory_from_environment,
        "auto inputs": auto_input_recording.session_factory_from_environment,
    }
    extra: dict[str, dict[str, Any]] = {
        "reconciliation store": {"scope": "s-1"},
        "heartbeat store": {"server_key": None},
    }
    bad_settings = _outcome(
        partial(
            heartbeat_binding.SqlHeartbeatStore.from_environment,
            {"SOVRA_DATABASE_URL": url, lease_heartbeat_store.INTERVAL_ENV: "soon"},
            org,
            server_key=None,
            request_id="r-1",
        )
    )
    check(
        cid,
        f"heartbeat store: malformed heartbeat settings are a ValueError carrying only the "
        f"refusal code, before any engine ({bad_settings!r})",
        type(bad_settings) is ValueError and str(bad_settings) == "invalid_heartbeat_settings",
    )

    def held(obj: object) -> list[object]:
        values: list[object] = []
        for value in getattr(obj, "__dict__", {}).values():
            values.append(value)
            values.extend(getattr(value, "__dict__", {}).values())
        return values

    for label, cls in classes.items():
        kw = {"request_id": "r-1", **extra.get(label, {})}
        missing = _outcome(partial(cls.from_environment, {}, org, **kw))
        check(
            cid,
            f"{label}: no database URL is a ValueError naming SOVRA_DATABASE_URL ({missing!r})",
            type(missing) is ValueError and "SOVRA_DATABASE_URL" in str(missing),
        )
        with _ProcessBoundary(_boundary(data=[pg])):
            built = _outcome(partial(cls.from_environment, {"SOVRA_DATABASE_URL": url}, org, **kw))
        values = held(built) if not isinstance(built, Exception) else []
        check(
            cid,
            f"{label}: built through the pin, it keeps its organization and request id "
            f"({built!r})",
            "r-1" in values and org in values,
        )
    for label, factory in factories.items():
        missing = _outcome(partial(factory, {}))
        check(
            cid,
            f"{label}: no database URL is a ValueError naming SOVRA_DATABASE_URL ({missing!r})",
            type(missing) is ValueError and "SOVRA_DATABASE_URL" in str(missing),
        )
    with _ProcessBoundary(_boundary(data=[pg])):
        made = auto_input_recording.session_factory_from_environment({"SOVRA_DATABASE_URL": url})
    check(
        cid,
        "auto inputs keep expire_on_commit=False on the pinned engine",
        getattr(made, "kw", {}).get("expire_on_commit") is False,
    )

    from workers.evaluation import __main__ as evaluation_main
    from workers.evaluation import case_artifact_writer, job_runner

    args = argparse.Namespace(
        max_steps=1,
        case_seconds=1.0,
        run_seconds=1.0,
        allowed_tool=["search"],
        organization_id=org,
        project_id=uuid.uuid4(),
        suite_id=uuid.uuid4(),
        model_version_id=None,
        baseline_catalog_entry_id=None,
        adapter="a",
        expected_source_fingerprint="f",
        tenant_namespace="t",
        bridge_run_id="b",
        # the parser's defaults for FTF-0614-P3's optional model route (no route: model-less)
        model_route=None,
        gateway_connection_id=None,
    )
    for env in (
        {},
        {"SOVRA_DATABASE_URL": url},
        {"SOVRA_DATABASE_URL": url, "SOVRA_EVALUATION_WORKER_ID": "   "},
    ):
        missing = _outcome(partial(evaluation_main.run_development_suite_command, args, env))
        check(
            cid,
            f"evaluation worker: a missing URL or worker id is a ValueError ({sorted(env)})",
            type(missing) is ValueError and "SOVRA_EVALUATION_WORKER_ID" in str(missing),
        )
    seen: dict[str, Any] = {}

    def fake_run(request: Any, **kwargs: Any) -> Any:
        seen["actor"] = request.actor
        return types.SimpleNamespace(status="recorded", document=lambda: {})

    real_run = job_runner.run_development_suite
    real_storage = case_artifact_writer.CaseArtifactStorage.from_env
    job_runner.run_development_suite = fake_run
    case_artifact_writer.CaseArtifactStorage.from_env = staticmethod(lambda _env: None)  # type: ignore[method-assign, assignment]
    try:
        with _ProcessBoundary(_boundary(data=[pg])):
            code, _doc = evaluation_main.run_development_suite_command(
                args, {"SOVRA_DATABASE_URL": url, "SOVRA_EVALUATION_WORKER_ID": "  worker-7  "}
            )
        with _ProcessBoundary(_boundary()):
            refused = _outcome(
                lambda: evaluation_main.run_development_suite_command(
                    args, {"SOVRA_DATABASE_URL": url, "SOVRA_EVALUATION_WORKER_ID": "w"}
                )
            )
    finally:
        job_runner.run_development_suite = real_run
        case_artifact_writer.CaseArtifactStorage.from_env = real_storage  # type: ignore[method-assign]
    check(
        cid,
        f"evaluation worker: the worker id is trimmed exactly, and the engine is pinned "
        f"({seen.get('actor')!r}, {refused!r})",
        code == evaluation_main._EXIT_CODES["recorded"]
        and getattr(seen.get("actor"), "actor_id", None) == "worker-7"
        and type(refused) is boundary_database.PlatformDatabaseNotPermittedError,
    )

    with _ProcessBoundary(_boundary(data=[pg])):
        bad_url = _outcome(lambda: boundary_database.platform_database_connect_args("::nope"))
    with _ProcessBoundary(_boundary(source=[pg])):
        bad_conninfo = _outcome(lambda: trace.postgres_source_pin("host='unterminated"))
    check(
        cid,
        f"a malformed database URL / conninfo is a typed refusal, never a crash "
        f"({bad_url!r}, {bad_conninfo!r})",
        type(bad_url) is boundary_database.PlatformDatabaseNotPermittedError
        and type(bad_conninfo) is trace.SourceUnavailableError,
    )


def test_boundary_request_validation() -> None:
    """open_boundary_stream refuses a malformed request before any socket, and a TCP
    destination must be a real port."""
    cid = "FTF-H027-P4C-B-DEADLINE"
    declared = _boundary(review=[EP])
    common: dict[str, Any] = {
        "organization_profile": "zero_egress",
        "project_profile": "zero_egress",
    }
    opener: Any = pb.open_boundary_stream
    for label, call in (
        (
            "a non-string method",
            lambda: opener(declared, "review", f"{BASE}/api/v1/status", method=5, **common),
        ),
        (
            "an unknown method",
            lambda: opener(declared, "review", f"{BASE}/api/v1/status", method="TRACE", **common),
        ),
        (
            "a str body",
            lambda: opener(
                declared, "review", f"{BASE}/api/v1/status", method="POST", body="x", **common
            ),
        ),
        (
            "a caller policy that is not a policy",
            lambda: opener(
                declared, "review", f"{BASE}/api/v1/status", caller_policy="x", **common
            ),
        ),
        (
            "a request path with a control character",
            lambda: opener(declared, "review", f"{BASE}/api/v1/st\x7fatus", **common),
        ),
    ):
        before = SERVER.requests
        exc = _outcome(call)
        check(
            cid,
            f"{label} is refused before any request ({exc!r})",
            type(exc) is pb.InvalidBoundaryRequestError and SERVER.requests == before,
        )
    tcp = {
        "name": "t",
        "scheme": "tcp",
        "host": "127.0.0.1",
        "port": 5432,
        "network": "127.0.0.1/32",
    }
    for port in (0, 65536, -1):
        exc = _outcome(
            partial(pb.admit_tcp_destination, _boundary(data=[tcp]), "data", "127.0.0.1", port)
        )
        check(
            cid, f"TCP port {port} is refused ({exc!r})", isinstance(exc, pb.PrivacyBoundaryError)
        )


def test_secret_write_is_json() -> None:
    """A secret write sends its JSON body with Content-Type application/json; a read sends
    none (the boundary transport carries the request headers unchanged)."""
    cid = "FTF-H027-P4C-B-SECRETS"
    SERVER.content_types = []
    with _ProcessBoundary(_boundary(secrets=[EP])):
        _outcome(
            lambda: secrets.store_secret_ref(
                config=SECRETS, mount="secret", path="factory/org1", field="api_key", value="v"
            )
        )
        _outcome(lambda: secrets.resolve_secret_ref(SECRET_REF, config=SECRETS))
    methods = dict(SERVER.content_types)
    check(
        cid,
        f"a write is JSON, a read carries no body type ({SERVER.content_types})",
        methods.get("POST") == "application/json" and methods.get("GET") is None,
    )


# -- sweep guard: every outbound transport call site is routed or a named exclusion -------

_TRANSPORT_NAMES = {
    "guarded_fetch",
    "guarded_stream_fetch",
    "urlopen",
    "create_engine",
    "engine_from_config",
    "create_connection",
    "HTTPConnection",
    "HTTPSConnection",
    "connect",
}
# Names that are transports only on a given module object (`socket.create_connection`,
# `psycopg.connect`); anywhere else the same name is a store function or a context manager.
_QUALIFIED_ONLY = {"create_connection": "socket", "connect": "psycopg"}

# (path, function name) -> why it is allowed to call a raw transport.
SWEEP_ALLOWED: dict[tuple[str, str], str] = {
    # FTF-H027-P3c-2: the evidence collector's control dial -- a plain connection to its own
    # loopback listener, made WITHOUT the boundary on purpose, to show the listener is
    # reachable when a refused dial reached nothing. Loopback literal, no content sent.
    ("apps/api/app/services/private_boundary_evidence.py", "_control"): (
        "excluded: the collector's control dial to its own loopback listener"
    ),
    ("packages/litellm_client/gateway_transport.py", "gateway_fetch"): "routed: gateway",
    ("packages/litellm_client/gateway_transport.py", "gateway_stream_fetch"): "routed: gateway",
    ("packages/litellm_client/secret_manager_integration.py", "_open"): "routed: secrets",
    ("packages/integrations/argilla/client.py", "_review_stream_fetch"): "routed: review",
    ("packages/integrations/mlflow/client.py", "_registry_fetch"): "routed: registry",
    (
        "apps/api/app/datasets/database_api_trace_source_contract_and_fail_closed_validation.py",
        "trace_source_fetch",
    ): "routed: source",
    ("packages/security/boundary_database.py", "create_platform_engine"): "routed: data",
    ("apps/api/alembic/env.py", "run_migrations_online"): "routed: data (pinned connect_args)",
    # FTF-H012-P2's Postgres source (on main): with a boundary, resolve_source_address requires
    # a declared `tcp` endpoint on `source` and every address in its network, and the driver
    # is called with that one address as `hostaddr` and every libpq parameter explicit; the
    # raw `psycopg.connect` is only the injectable default those calls use.
    ("apps/api/app/datasets/source_postgres.py", "connect_source"): "routed: source (pinned)",
    ("apps/api/app/datasets/source_postgres.py", "snapshot_postgres_source"): (
        "routed: source (pinned)"
    ),
    ("apps/api/app/datasets/source_postgres.py", "postgres_extract_chunks"): (
        "routed: source (pinned)"
    ),
    ("apps/api/app/datasets/dataset_source_ingestion_service.py", "<module>"): (
        "routed: source (IngestionRuntime.connect, passed only to source_postgres)"
    ),
    ("apps/api/app/datasets/source_s3.py", "fetch"): (
        "routed: source (boundary_fetch with a boundary; the raw call is its no-boundary path)"
    ),
    ("apps/api/app/datasets/source_s3.py", "open"): (
        "routed: source (open_boundary_stream with a boundary; the raw call is its no-boundary "
        "path)"
    ),
    (
        "apps/api/app/datasets/database_api_trace_source_contract_and_fail_closed_validation.py",
        "validate_and_preview_postgres_source",
    ): "routed: source (postgres_source_pin before connect)",
    ("workers/evaluation/llm_judge_grader.py", "_judge_fetch"): "routed: judge",
    ("workers/training/object_store_probe.py", "_open"): "routed: training",
    ("apps/api/app/auth/oidc_login.py", "identity_provider_opener"): "routed: identity",
    # FTF-1003-P3: the serving controller's bounded front relays a client's request to the
    # engine it supervises on loopback -- not an egress, no boundary surface applies. Accepted
    # only as a PROVEN loopback relay (FTF-1804 F37 loopback_proof), never as a named skip.
    # Statically, `test_front_relay_pinned` reddens this sweep if the relay's target expression,
    # the guard that decides on it, the ENGINE_HOST literal or the single store of the engine
    # port changes. At run time, test_ftf_1003_p3's `relay_target_proof` proves what the static
    # pin cannot: the guard's own verdicts, the forwarded headers, and a transport reached by
    # another spelling (`getattr(socket, ...)`).
    ("workers/deploy/adapters/vllm_adapter/serving_front.py", "_relay"): (
        "proven loopback relay to the controller's own engine (FTF-1003-P3; FTF-1804 F37"
        " loopback_proof; target pinned by test_front_relay_pinned)"
    ),
    # FTF-H027-P3b: the readiness probe, one connector per surface (connect_in_boundary when set).
    ("apps/api/app/config/docker_local_stack.py", "_connect_data"): "routed: data",
    ("apps/api/app/config/docker_local_stack.py", "_connect_history"): "routed: history",
    ("apps/api/app/config/docker_local_stack.py", "_connect_gateway"): "routed: gateway",
}

# Modules whose transports are excluded wholesale, with the reason (PR body sweep table).
SWEEP_EXCLUDED_MODULES: dict[str, str] = {
    "packages/security/outbound_guard.py": "the FTF-H006 transport itself",
    "packages/security/privacy_boundary.py": "the boundary transport itself",
    "packages/security/boundary_refusal.py": (
        "P4c-B2: the H006 guard only where no boundary is enforced, refused otherwise"
    ),
    "apps/api/app/target_connectors/github_source_snapshot_resolver.py": (
        "acquisition-stage resolver: profile-checked (FTF-H027-P4c-C acquisition_fetch)"
    ),
    "apps/api/app/target_connectors/github_app_token_read_only_secret_integration.py": (
        "acquisition-stage resolver: profile-checked (FTF-H027-P4c-C acquisition_fetch)"
    ),
    "apps/api/app/target_connectors/github_branch_ref_resolver.py": (
        "acquisition-stage resolver: profile-checked (FTF-H027-P4c-C acquisition_fetch)"
    ),
    "apps/api/app/target_connectors/github_accessible_repository_listing.py": (
        "acquisition-stage resolver: profile-checked (FTF-H027-P4c-C acquisition_fetch)"
    ),
    "apps/api/app/artifacts/hugging_face_artifact_resolver.py": (
        "acquisition-stage resolver: profile-checked (FTF-H027-P4c-C acquisition_fetch)"
    ),
    "apps/api/app/artifacts/base_model_revision_digest_resolver.py": (
        "acquisition-stage resolver: profile-checked (FTF-H027-P4c-C acquisition_fetch)"
    ),
}


def _transport_sites() -> list[tuple[str, str, str]]:
    """(path, enclosing function, transport name) for every reference to a raw transport
    in product code -- a call or a default-argument reference."""
    found: list[tuple[str, str, str]] = []
    for top in ("apps/api", "workers", "packages"):
        for path in sorted((ROOT / top).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or "/node_modules/" in rel:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            stack: list[str] = []

            def visit(node: ast.AST, rel: str = rel, stack: list[str] = stack) -> None:
                pushed = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
                if pushed:
                    stack.append(node.name)  # type: ignore[attr-defined]
                where = stack[-1] if stack else "<module>"
                if isinstance(node, ast.Name | ast.Attribute) and isinstance(node.ctx, ast.Load):
                    name = node.id if isinstance(node, ast.Name) else node.attr
                    owner = _QUALIFIED_ONLY.get(name)
                    qualified = (
                        isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name)
                        and node.value.id == owner
                    )
                    if name in _TRANSPORT_NAMES and (owner is None or qualified):
                        found.append((rel, where, name))
                if isinstance(node, ast.ImportFrom | ast.Import):
                    # An aliased import of a transport would hide every later use.
                    for alias in node.names:
                        leaf = alias.name.rsplit(".", 1)[-1]
                        if alias.asname and (
                            leaf in _TRANSPORT_NAMES or alias.name in ("psycopg", "socket")
                        ):
                            found.append((rel, f"<import {alias.asname}>", leaf))
                for child in ast.iter_child_nodes(node):
                    visit(child)
                if pushed:
                    stack.pop()

            visit(tree)
    return found


FRONT_RELAY = "workers/deploy/adapters/vllm_adapter/serving_front.py"
FRONT_RELAY_TARGET = "(ENGINE_HOST, self._engine_port)"


def _front_relay_problems(source: str) -> list[str]:
    """Why the front's relay is no longer the proven loopback relay its sweep exclusion names
    (empty = still pinned): ENGINE_HOST is the one module literal "127.0.0.1", never reassigned;
    `_relay` makes exactly one transport call, to exactly `FRONT_RELAY_TARGET`; and before it,
    the literal-loopback guard `loopback_target` is asked about that same target."""
    tree = ast.parse(source)
    problems: list[str] = []
    literal = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [ast.unparse(t) for t in node.targets] == ["ENGINE_HOST"]
    ]
    if len(literal) != 1 or ast.unparse(literal[0].value) != "'127.0.0.1'":
        problems.append("ENGINE_HOST is not the one module literal '127.0.0.1'")
    stores = [
        node
        for node in ast.walk(tree)
        if (
            isinstance(node, ast.Name)
            and node.id == "ENGINE_HOST"
            and isinstance(node.ctx, ast.Store)
        )
        or (isinstance(node, ast.Global) and "ENGINE_HOST" in node.names)
        or (
            isinstance(node, ast.Attribute)
            and node.attr == "ENGINE_HOST"
            and isinstance(node.ctx, ast.Store)
        )
    ]
    if len(stores) != 1:
        problems.append(f"ENGINE_HOST is assigned {len(stores)} times")
    relay = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_relay"
    ]
    if len(relay) != 1:
        return [*problems, "no single _relay"]
    calls = [node for node in ast.walk(relay[0]) if isinstance(node, ast.Call)]
    transports = [c for c in calls if ast.unparse(c.func).split(".")[-1] in _TRANSPORT_NAMES]
    if len(transports) != 1 or ast.unparse(transports[0].func) != "socket.create_connection":
        problems.append(
            f"_relay makes {len(transports)} transport calls, not one create_connection"
        )
    elif not transports[0].args or ast.unparse(transports[0].args[0]) != FRONT_RELAY_TARGET:
        problems.append("_relay's target expression changed")
    else:
        # the guard must decide: `if not loopback_target(<same target>): return ...` before connect
        guards = [
            node
            for node in ast.walk(relay[0])
            if isinstance(node, ast.If)
            and ast.unparse(node.test) == "not loopback_target(ENGINE_HOST, self._engine_port)"
            and isinstance(node.body[0], ast.Return)
            and node.lineno < transports[0].lineno
        ]
        if not guards:
            problems.append("no literal-loopback guard on the same target before the connect")
    # the port half of the target: set once, in ServingFront.__init__, from its own parameter --
    # never from a request, and never through setattr, __dict__, a method or a property
    port_stores = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "_engine_port"
        and isinstance(node.ctx, ast.Store | ast.Del)
    ]
    inits = [
        fn
        for cls in tree.body
        if isinstance(cls, ast.ClassDef) and cls.name == "ServingFront"
        for fn in cls.body
        if isinstance(fn, ast.FunctionDef) and fn.name == "__init__"
    ]
    in_init = [
        node
        for fn in inits
        for node in ast.walk(fn)
        if isinstance(node, ast.Assign)
        and [ast.unparse(t) for t in node.targets] == ["self._engine_port"]
        and ast.unparse(node.value) == "engine_port"
    ]
    if len(port_stores) != 1 or len(in_init) != 1:
        problems.append(f"_engine_port is stored {len(port_stores)} times, not once from __init__")
    if any(
        (isinstance(node, ast.Constant) and node.value == "_engine_port")
        or (isinstance(node, ast.keyword) and node.arg == "_engine_port")
        for node in ast.walk(tree)
    ) or any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == "_engine_port"
        for node in ast.walk(tree)
    ):
        problems.append("_engine_port is reachable by name (setattr, __dict__) or as a method")
    return problems


def test_front_relay_pinned() -> None:
    cid = "FTF-H027-P4C-B-FRONT-RELAY"
    # (the module that builds the front never writing its port is pinned in test_ftf_1003_p3)
    source = (ROOT / FRONT_RELAY).read_text(encoding="utf-8")
    problems = _front_relay_problems(source)
    check(
        cid, f"the front's relay is the pinned, proven loopback relay ({problems})", problems == []
    )
    check(
        cid,
        "the sweep exclusion names its proof",
        "FTF-1804 F37 loopback_proof" in SWEEP_ALLOWED[(FRONT_RELAY, "_relay")],
    )
    faults = {
        "target from a header": (FRONT_RELAY_TARGET, "(handler.headers.get('Host'), 80)"),
        "target port from the request": (FRONT_RELAY_TARGET, "(ENGINE_HOST, int(path[1:]))"),
        "non-loopback literal": ('ENGINE_HOST = "127.0.0.1"', 'ENGINE_HOST = "10.0.0.5"'),
        "hostname literal": ('ENGINE_HOST = "127.0.0.1"', 'ENGINE_HOST = "localhost"'),
        "guard dropped": (
            "if not loopback_target(ENGINE_HOST, self._engine_port):",
            "if False:",
        ),
        "guard result ignored": (
            "        if not loopback_target(ENGINE_HOST, self._engine_port):\n"
            '            return self.refuse(connection, 500, "engine_target_not_loopback")\n',
            "        loopback_target(ENGINE_HOST, self._engine_port)\n",
        ),
        "port from a request header": (
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
            "        self._engine_port = int(handler.headers.get('X-Engine-Port', 0))\n"
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
        ),
        "port through setattr": (
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
            "        setattr(self, '_engine_port', 1)\n"
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
        ),
        "port through __dict__": (
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
            "        self.__dict__['_engine_port'] = 1\n"
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
        ),
        "port through __dict__.update": (
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
            "        self.__dict__.update(_engine_port=1)\n"
            "        if not loopback_target(ENGINE_HOST, self._engine_port):",
        ),
        "port as a property": (
            "    def start(self) -> None:",
            "    @property\n    def _engine_port(self) -> int:\n        return 1\n\n"
            "    def start(self) -> None:",
        ),
        "port not from the parameter": (
            "        self._engine_port = engine_port\n",
            "        self._engine_port = limits.max_in_flight\n",
        ),
        "a second connect": (
            "upstream = socket.create_connection(",
            "socket.create_connection(('10.0.0.5', 80))\n"
            "            upstream = socket.create_connection(",
        ),
    }
    red = []
    for name, (old, new) in faults.items():
        if source.count(old) < 1:
            red.append(f"{name}: anchor missing")
            continue
        red.append(name if _front_relay_problems(source.replace(old, new, 1)) else f"{name}: GREEN")
    check(cid, f"every fault on the relay's target reddens the pin ({red})", red == list(faults))


def test_sweep() -> None:
    cid = "FTF-H027-P4C-B-SWEEP"
    sites = _transport_sites()
    unlisted = sorted(
        {
            (rel, fn, name)
            for rel, fn, name in sites
            if rel not in SWEEP_EXCLUDED_MODULES and (rel, fn) not in SWEEP_ALLOWED
        }
    )
    check(
        cid,
        "every raw outbound transport in product code is routed or a named exclusion: "
        f"{unlisted}",
        not unlisted,
    )
    stale = sorted(key for key in SWEEP_ALLOWED if (key[0], key[1]) not in {s[:2] for s in sites})
    check(cid, f"no routed entry is stale: {stale}", not stale)


# -- faults ----------------------------------------------------------------------------

TARGETS = {
    "boundary": ROOT / "packages" / "security" / "privacy_boundary.py",
    "secrets": ROOT / "packages" / "litellm_client" / "secret_manager_integration.py",
    "main": ROOT / "apps" / "api" / "app" / "main.py",
    "argilla": ROOT / "packages" / "integrations" / "argilla" / "client.py",
    "mlflow": ROOT / "packages" / "integrations" / "mlflow" / "client.py",
    "preview": ROOT / "apps/api/app/datasets/s3_minio_source_validation_metadata_preview.py",
    "trace": ROOT
    / "apps/api/app/datasets/database_api_trace_source_contract_and_fail_closed_validation.py",
    "database": ROOT / "packages" / "security" / "boundary_database.py",
    "alembic": ROOT / "apps" / "api" / "alembic" / "env.py",
    "training_job_prepare": ROOT / "workers" / "training" / "training_job_prepare.py",
    "training_cli": ROOT / "workers" / "training" / "__main__.py",
    "evidence": ROOT / "packages" / "security" / "zero_egress_qualification_report.py",
}

FAULTS: list[tuple[str, str, str, str]] = [
    (
        "database",
        "a host list's unparseable ports escape as an uncoded ValueError",
        r"except \(ArgumentError, ValueError\):",
        "except ArgumentError:",
    ),
    (
        "database",
        "a driver that takes no hostaddr admitted unpinned",
        r'        or url\.get_driver_name\(\) != "psycopg"\n',
        "",
    ),
    (
        "secrets",
        "the secret read on the wrong surface",
        r'surface="secrets", timeout',
        'surface="gateway", timeout',
    ),
    (
        "secrets",
        "the boundary gate skipped for secrets",
        r'    if "packages\.security\.privacy_boundary" in sys\.modules'
        r" or _BOUNDARY_ENV_VAR in os\.environ:\n        from packages",
        "    if False:\n        from packages",
    ),
    (
        "secrets",
        "a secret refusal surfaced as a plain backend error",
        r"raise SecretBackendRefusedError\(\n",
        "raise SecretBackendError(\n",
    ),
    (
        "secrets",
        "the refusal leaking into the retry loop",
        r"        except BOUNDARY_REFUSALS:\n            raise SecretBackendRefusedError",
        "        except ():\n            raise SecretBackendRefusedError",
    ),
    (
        "secrets",
        "the start-up check inverted",
        r"\.endpoint is None:\n        raise SecretBackendNotPermittedError",
        ".endpoint is not None:\n        raise SecretBackendNotPermittedError",
    ),
    (
        "main",
        "create_app skips the secret-backend check",
        r"    require_secret_backend_in_boundary\(",
        "    (lambda *_a: None)(",
    ),
    (
        "argilla",
        "Argilla on the wrong surface",
        r'REVIEW_SURFACE = "review"',
        'REVIEW_SURFACE = "data"',
    ),
    (
        "argilla",
        "the boundary gate skipped for Argilla",
        r'    if \(\n        "packages\.security\.privacy_boundary" not in sys\.modules\n'
        r"        and _BOUNDARY_ENV_VAR not in os\.environ\n    \):\n"
        r"        return guarded_stream_fetch",
        "    if True:\n        return guarded_stream_fetch",
    ),
    (
        "argilla",
        "Argilla calling the raw transport",
        r"            stream = _review_stream_fetch\(",
        "            stream = guarded_stream_fetch(",
    ),
    (
        "mlflow",
        "MLflow on the wrong surface",
        r'REGISTRY_SURFACE = "registry"',
        'REGISTRY_SURFACE = "data"',
    ),
    (
        "mlflow",
        "MLflow calling the raw transport",
        r"            response = _registry_fetch\(",
        "            response = guarded_fetch(",
    ),
    (
        "preview",
        "the preview default left on the raw transport",
        r"    fetch: GuardedFetchFn = preview_fetch,",
        '    fetch: GuardedFetchFn = __import__("packages.security.outbound_guard", '
        'fromlist=["x"]).guarded_fetch,',
    ),
    (
        "preview",
        "a preview refusal typed as a validation defect (S3 ingestion would misreport it)",
        r"class PreviewDestinationRefusedError\(OutboundPolicyError\):",
        "class PreviewDestinationRefusedError(S3MinioSourceValidationError, OutboundPolicyError):",
    ),
    (
        "preview",
        "a preview refusal reported as an outage",
        r"        except OutboundPolicyError:\n            # Content-free",
        "        except KeyError:\n            # Content-free",
    ),
    (
        "trace",
        "the trace source default left on the raw transport",
        r"    fetch: GuardedFetchFn = trace_source_fetch,",
        "    fetch: GuardedFetchFn = guarded_fetch,",
    ),
    (
        "trace",
        "the Postgres source connecting without its pin",
        r"autocommit=False, \*\*pin\)",
        "autocommit=False)",
    ),
    (
        "database",
        "a platform URL with its own hostaddr admitted",
        r'        or "hostaddr" in url.query\n',
        "",
    ),
    (
        "database",
        "a platform DB outage reported as a refusal",
        r"        raise PlatformDatabaseUnreachableError\(\) from None",
        "        raise PlatformDatabaseNotPermittedError() from None",
    ),
    (
        "boundary",
        "the boundary watchdog not started",
        r"    watchdog = None if remaining is None else _Watchdog\(conn, remaining\)",
        "    watchdog = None",
    ),
    (
        "boundary",
        "the deadline dropped through the boundary",
        r"        boundary, surface, url, policy, method, headers, body, timeout, deadline\n",
        "        boundary, surface, url, policy, method, headers, body, timeout\n",
    ),
    (
        "boundary",
        "a malformed deadline admitted through the boundary",
        r"    if not _valid_deadline\(deadline\):\n        # The plain path",
        "    if False:\n        # The plain path",
    ),
    (
        "boundary",
        "a TCP refusal not recorded as an event",
        r"    except BOUNDARY_REFUSALS as exc:\n        _record_refusal\(surface, exc\)\n"
        r"        raise\n\n\ndef _headers",
        "    except ():\n        raise\n\n\ndef _headers",
    ),
    (
        "secrets",
        "the secret gate ignoring SOVRA_PRIVATE_BOUNDARY",
        r" or _BOUNDARY_ENV_VAR in os\.environ:",
        ":",
    ),
    (
        "argilla",
        "the Argilla gate ignoring SOVRA_PRIVATE_BOUNDARY",
        r" and _BOUNDARY_ENV_VAR not in os\.environ",
        "",
    ),
    (
        "mlflow",
        "the MLflow gate ignoring SOVRA_PRIVATE_BOUNDARY",
        r" and _BOUNDARY_ENV_VAR not in os\.environ",
        "",
    ),
    (
        "trace",
        "the trace-source gate ignoring SOVRA_PRIVATE_BOUNDARY",
        r" or _BOUNDARY_ENV_VAR in os\.environ",
        "",
    ),
    (
        "database",
        "the platform-database gate ignoring SOVRA_PRIVATE_BOUNDARY",
        r" and _BOUNDARY_ENV_VAR not in os\.environ",
        "",
    ),
    (
        "database",
        "a platform URL with its own port admitted",
        r'        or "port" in url\.query\n',
        "",
    ),
    (
        "database",
        "the platform pin leaving the port to libpq",
        r'    return \{"hostaddr": pinned, "port": port\}',
        '    return {"hostaddr": pinned}',
    ),
    (
        "trace",
        "the Postgres source pin leaving the port to libpq",
        r'    return \{"hostaddr": pinned, "port": str\(port\)\}',
        '    return {"hostaddr": pinned}',
    ),
    (
        "trace",
        "a Postgres conninfo with its own service admitted",
        r'\("hostaddr", "service"\)',
        '("hostaddr",)',
    ),
    (
        "trace",
        "a Postgres source outage reported as a refusal",
        r"        raise SourceUnavailableError\("
        r'"the declared Postgres source did not resolve"\) from None',
        "        raise TraceSourceDestinationRefusedError() from None",
    ),
    (
        "evidence",
        "a routed surface missing from the zero-egress evidence probe",
        r'            "source",\n            "preview",\n',
        '            "source",\n',
    ),
    (
        "training_job_prepare",
        "`training-job prepare` overriding the routed fetch with the raw transport",
        r"    fetch: Callable\[\.\.\., Any\] = _fetch_in_boundary,",
        "    fetch: Callable[..., Any] = __import__("
        '"packages.security.outbound_guard", fromlist=["x"]).guarded_fetch,',
    ),
    (
        "training_cli",
        "the `training-job prepare` entry point passing a raw transport of its own",
        r"ARTIFACT_FETCH: Callable\[\.\.\., Any\] \| None = None\n",
        "ARTIFACT_FETCH: Callable[..., Any] | None = __import__("
        '"packages.security.outbound_guard", fromlist=["x"]).guarded_fetch\n',
    ),
    (
        "training_cli",
        "the `training-job prepare` entry point dropping prepare_job's routed default",
        r"    fetch = \{\} if ARTIFACT_FETCH is None else \{\"fetch\": ARTIFACT_FETCH\}\n",
        '    fetch = {"fetch": __import__('
        '"packages.security.outbound_guard", fromlist=["x"]).guarded_fetch}\n',
    ),
    (
        "trace",
        "the Postgres source pinned to a fixed port",
        r'    return \{"hostaddr": pinned, "port": str\(port\)\}',
        '    return {"hostaddr": pinned, "port": "5432"}',
    ),
    (
        "alembic",
        "migrations opening an unpinned engine",
        r"        connect_args=platform_database_connect_args\("
        r"configuration\[\"sqlalchemy\.url\"\]\),\n",
        "",
    ),
]


# -- the routed functions' own contract branches -----------------------------------------
#
# `scripts/mutation_gate.py` judges every function this PR changes by the changed task suites
# that reference its module, so the pre-existing contract branches of the functions routed
# here are pinned here too, against the same stand-ins (or a scripted response / connection
# where the branch is a reply no real stand-in would choose to give).


def _reply(body: bytes, status: int = 200) -> GuardedResponse:
    return GuardedResponse(status=status, headers={}, body=body, final_url=BASE)


def _scripted_fetch(
    replies: Callable[[int], GuardedResponse | Exception],
) -> tuple[Callable[..., GuardedResponse], list[str]]:
    sent: list[str] = []

    def fetch(url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
        sent.append(url)
        reply = replies(len(sent))
        if isinstance(reply, Exception):
            raise reply
        return reply

    return fetch, sent


def test_rest_and_preview_contracts() -> None:
    cid = "FTF-H027-P4C-B-SOURCE"

    def rest(replies: Callable[[int], Any], **changes: Any) -> tuple[Any, list[str]]:
        fetch, sent = _scripted_fetch(replies)
        conf = dataclasses.replace(_REST, **changes)
        return (
            _outcome(lambda: trace.validate_and_preview_rest_trace_source(conf, fetch=fetch)),
            sent,
        )

    def page(n: int) -> GuardedResponse:
        return _reply(json.dumps({"records": [{"id": n}, {"id": -n}], "next": f"c{n}"}).encode())

    out, sent = rest(page, base_url="")
    check(
        cid,
        f"REST source: an empty base_url is refused before any fetch ({out!r})",
        type(out) is trace.SourceUnavailableError
        and str(out) == "base_url must be a non-empty string"
        and sent == [],
    )
    out, sent = rest(page, max_preview_records=1)
    check(
        cid,
        f"REST source: max_preview_records=1 previews exactly one record ({out!r})",
        isinstance(out, trace.RestTraceSourceValidationResult)
        and out.records == ({"id": 1},)
        and out.truncated
        and len(sent) == 1,
    )
    out, sent = rest(page, max_preview_records=10, max_page_fetches=2)
    check(
        cid,
        f"REST source: the page-fetch bound stops an endless listing ({out!r}, {len(sent)})",
        type(out) is trace.SourceUnavailableError
        and "exceeded max_page_fetches (2)" in str(out)
        and len(sent) == 2,
    )
    out, sent = rest(lambda _n: OutboundGuardError("down"))
    check(
        cid,
        f"REST source: an unreachable source is an outage, never a refusal ({out!r})",
        type(out) is trace.SourceUnavailableError and len(sent) == 1,
    )
    out, _sent = rest(partial(lambda b, _n: _reply(b), b"{not json"))
    check(
        cid,
        f"REST source: a body that is not JSON is an unknown contract ({out!r})",
        type(out) is trace.UnknownSourceContractError
        and str(out).startswith("the REST/trace source's response was not valid JSON"),
    )
    for label, body, message in (
        ("a non-object body", b"[1]", "the REST/trace source's response was not a JSON object"),
        (
            "a non-object record",
            b'{"records": [1], "next": null}',
            "the REST/trace source's records array contained a non-object entry",
        ),
    ):
        out, _sent = rest(partial(lambda b, _n: _reply(b), body))
        check(
            cid,
            f"REST source: {label} is an unknown contract ({out!r})",
            type(out) is trace.UnknownSourceContractError and str(out) == message,
        )

    cid = "FTF-H027-P4C-B-PREVIEW"

    def listing(replies: Callable[[int], Any], **changes: Any) -> tuple[Any, list[str]]:
        fetch, sent = _scripted_fetch(replies)
        conf = dataclasses.replace(_S3, **changes)
        return (
            _outcome(
                lambda: preview.validate_and_preview_s3_minio_source(
                    conf, policy=POLICY, fetch=fetch
                )
            ),
            sent,
        )

    def ok(_n: int) -> GuardedResponse:
        return _reply(_LIST_VERSIONS)

    for bucket in ("", 5):
        out, sent = listing(ok, bucket=bucket)
        check(
            cid,
            f"S3 preview: bucket {bucket!r} is refused before any request ({out!r})",
            type(out) is preview.S3MinioSourceValidationError and sent == [],
        )
    for prefix in ("", "/", "//"):
        out, sent = listing(ok, tenant_key_prefix=prefix)
        check(
            cid,
            f"S3 preview: tenant prefix {prefix!r} is an overly broad grant ({out!r})",
            type(out) is preview.OverlyBroadGrantError and sent == [],
        )
    out, sent = listing(lambda _n: _reply(b"<Error/>", status=503))
    check(
        cid,
        f"S3 preview: a non-200 listing is an outage naming the status ({out!r})",
        type(out) is preview.SourceUnavailableError
        and str(out).startswith("unexpected HTTP 503 listing bucket"),
    )

    cid = "FTF-H027-P4C-B-REGISTRY"
    before = SERVER.requests
    out = _outcome(
        lambda: mlflow.MlflowClient(BASE, POLICY, token="t\r\nX-Evil: 1").get_or_create_experiment(
            "exp"
        )
    )
    check(
        cid,
        f"MLflow: a token with a control character is refused before any request, without "
        f"echoing the token ({out!r})",
        type(out) is mlflow.TrackingRejectedError
        and str(out) == "token contains control characters"
        and SERVER.requests == before,
    )


class _ScriptedPostgres:
    """A scripted psycopg connection for the DB-less mutation gate (Control-plane ruling,
    2026-12-02, option (a)): the real-PostgreSQL proof of `validate_and_preview_postgres_source`
    is tests/integration/test_ftf_0500c_database_api_trace_source.py; this double only pins
    the function's own logic -- the statement_timeout readback, the null-key scan, the
    watermark count, the windowed SELECT with its lookahead row, the column list, and a
    driver error -- by the SQL it sends and the typed result it returns."""

    def __init__(
        self,
        *,
        timeout: object = "5s",
        rows: tuple[tuple[object, ...], ...] = (),
        error: Exception | None = None,
    ) -> None:
        self.timeout = timeout
        self.rows = rows
        self.error = error
        self.sent: list[tuple[str, object]] = []

    def connect(self, conninfo: str, **kwargs: Any) -> _ScriptedPostgres:
        if self.error is not None:
            raise self.error
        return self

    def __enter__(self) -> _ScriptedPostgres:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def transaction(self) -> contextlib.nullcontext[None]:
        return contextlib.nullcontext()

    def execute(self, query: Any, params: object = None) -> Any:
        text = query if isinstance(query, str) else query.as_string(None)
        self.sent.append((text, params))
        rows: list[tuple[object, ...]] = []
        if text == "SHOW statement_timeout":
            rows = [(self.timeout,)]
        elif "IS NULL" in text:
            rows = [(False,)]
        elif text.startswith("SELECT count(*)"):
            rows = [(1,)]
        elif "__tied_with_prev" in text:
            rows = list(self.rows)
        return types.SimpleNamespace(
            fetchone=lambda: rows[0] if rows else None, fetchall=lambda: list(rows)
        )

    def window(self) -> tuple[str, object]:
        return next((t, p) for t, p in self.sent if "__tied_with_prev" in t)


def test_postgres_preview_logic() -> None:
    cid = "FTF-H027-P4C-B-SOURCE"
    config = trace.PostgresSourceConfig(
        conninfo="host=127.0.0.1 port=5432 dbname=d user=u",
        schema="s",
        table="t",
        columns=("ID", "body"),
        stable_key_column="id",
        max_preview_records=2,
    )

    def preview_rows(pg: _ScriptedPostgres, resume: object = None) -> Any:
        return _outcome(
            lambda: trace.validate_and_preview_postgres_source(
                config, resume_after_key=resume, connect=cast(Any, pg.connect)
            )
        )

    pg = _ScriptedPostgres(rows=((1, "A", "a", False), (2, "B", "b", False)))
    out = preview_rows(pg)
    sql_text, params = pg.window()
    check(
        cid,
        f"Postgres preview: exactly a page of rows is the whole listing, not truncated, keyed "
        f"on its own column and every declared column ({out!r}, {sql_text})",
        isinstance(out, trace.PostgresSourceValidationResult)
        and [r.values for r in out.rows] == [(1, "A", "a"), (2, "B", "b")]
        and not out.truncated
        and out.next_watermark == 2
        and sql_text.startswith('SELECT "id", "ID", "body", ')
        and "WHERE" not in sql_text
        and params == (3,),
    )
    pg = _ScriptedPostgres(rows=((3, "C", "c", False), (4, "D", "d", False), (5, "E", "e", False)))
    out = preview_rows(pg, resume=2)
    sql_text, params = pg.window()
    check(
        cid,
        f"Postgres preview: a resumed preview selects after the watermark and reports the "
        f"lookahead row as truncation ({out!r}, {sql_text}, {params})",
        isinstance(out, trace.PostgresSourceValidationResult)
        and [r.values[0] for r in out.rows] == [3, 4]
        and out.truncated
        and 'WHERE "id" > %s' in sql_text
        and params == (2, 3),
    )
    for observed in ("0", " 0", "0 ", b"0", None):
        pg = _ScriptedPostgres(timeout=observed, rows=((1, "A", "a", False),))
        out = preview_rows(pg)
        check(
            cid,
            f"Postgres preview: a statement_timeout read back as {observed!r} refuses before "
            f"any row ({out!r})",
            type(out) is trace.SourceUnavailableError
            and "did not accept a real statement_timeout" in str(out)
            and not any("__tied_with_prev" in t for t, _p in pg.sent),
        )
    for label, rows in (
        ("a NULL key inside the page", ((None, "A", "a", False),)),
        (
            "a NULL key in the lookahead row",
            ((1, "A", "a", False), (2, "B", "b", False), (None, "C", "c", False)),
        ),
        ("a key tied inside the page", ((1, "A", "a", False), (1, "B", "b", True))),
        (
            "a key tied across the page boundary",
            ((1, "A", "a", False), (2, "B", "b", False), (2, "C", "c", True)),
        ),
    ):
        out = preview_rows(_ScriptedPostgres(rows=rows))
        check(
            cid,
            f"Postgres preview: {label} is a non-unique stable key ({out!r})",
            type(out) is trace.NonUniqueStableKeyError,
        )
    out = preview_rows(_ScriptedPostgres(error=psycopg.OperationalError("server closed")))
    check(
        cid,
        f"Postgres preview: a driver error is an outage ({out!r})",
        type(out) is trace.SourceUnavailableError
        and str(out) == "a real Postgres error occurred: server closed",
    )


def test_boundary_deadline_edges() -> None:
    cid = "FTF-H027-P4C-B-DEADLINE"
    declared = _boundary(review=[EP])
    url = f"{BASE}/api/v1/status"
    before = SERVER.requests
    exc = _outcome(
        lambda: pb.open_boundary_stream(
            declared,
            "review",
            url,
            deadline=0,
            organization_profile="zero_egress",
            project_profile="zero_egress",
        )
    )
    check(
        cid,
        f"open_boundary_stream refuses a non-positive deadline before any socket ({exc!r})",
        type(exc) is pb.InvalidBoundaryRequestError and SERVER.requests == before,
    )
    outcomes = []
    with _ProcessBoundary(declared):
        for _ in range(5):
            outcomes.append(
                _outcome(
                    partial(
                        pb.guarded_stream_fetch_in_boundary,
                        url,
                        POLICY,
                        surface="review",
                        method="GET",
                        deadline=1e-9,
                    )
                )
            )
    check(
        cid,
        f"a deadline spent before the connection is built fails as a transport failure, with "
        f"no request ({outcomes[0]!r})",
        all(type(o) is OutboundGuardError for o in outcomes) and SERVER.requests == before,
    )
    conn = pb._build_connection("http", "127.0.0.1", "127.0.0.1", PORT, 5.0)
    watchdog = pb._Watchdog(conn, 30.0)
    fired = watchdog.finish()
    watchdog._expire()  # a timer firing after the call finished
    check(
        cid,
        "a watchdog that fires after its call finished never marks or aborts the connection",
        fired is False and not cast(Any, conn)._deadline_expired.is_set(),
    )
    for label, target, policy in (
        ("userinfo in the URL", f"http://u:p@127.0.0.1:{PORT}/api/v1/status", POLICY),
        (
            "a scheme the caller's policy does not allow",
            url,
            dataclasses.replace(POLICY, allowed_schemes=frozenset({"https"})),
        ),
        (
            "a port the caller's policy does not allow",
            url,
            dataclasses.replace(POLICY, allowed_ports=frozenset({PORT + 1})),
        ),
    ):
        with _ProcessBoundary(declared):
            exc = _outcome(
                partial(
                    pb.guarded_stream_fetch_in_boundary,
                    target,
                    policy,
                    surface="review",
                    method="GET",
                )
            )
        check(
            cid,
            f"the caller's policy shapes the URL first: {label} is refused, no request "
            f"({exc!r})",
            type(exc) is OutboundPolicyError and SERVER.requests == before,
        )


def test_migrations_refused() -> None:
    """alembic's online migration path opens the platform database through the boundary:
    with `data` undeclared it is refused before any connection."""
    from alembic import command
    from alembic.config import Config

    cid = "FTF-H027-P4C-B-DATA"
    alembic_config = Config(str(ROOT / "apps" / "api" / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(ROOT / "apps" / "api" / "alembic"))
    os.environ["SOVRA_DATABASE_URL"] = "postgresql+psycopg://u:p@127.0.0.1:5432/d"
    try:
        with _ProcessBoundary(_boundary()):
            events_before = len(pb.refusal_events())
            out = _outcome(lambda: command.upgrade(alembic_config, "head"))
            events = pb.refusal_events()[events_before:]
    finally:
        os.environ.pop("SOVRA_DATABASE_URL", None)
    check(
        cid,
        f"migrations against an undeclared platform database are refused before connecting "
        f"({out!r}, {events})",
        type(out) is boundary_database.PlatformDatabaseNotPermittedError
        and len(events) == 1
        and events[0][0] == "data",
    )


def run_faults() -> None:
    originals = {name: path.read_text(encoding="utf-8") for name, path in TARGETS.items()}
    try:
        for target, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(
                pattern, replacement.replace("\\", "\\\\"), originals[target], count=1
            )
            check("FTF-H027-P4C-B-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            TARGETS[target].write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4CB_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                TARGETS[target].write_text(originals[target], encoding="utf-8")
            check(
                "FTF-H027-P4C-B-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for name, text in originals.items():
            TARGETS[name].write_text(text, encoding="utf-8")
    for name, text in originals.items():
        check(
            "FTF-H027-P4C-B-FAULT",
            f"restored byte-identical: {TARGETS[name].name}",
            TARGETS[name].read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    pb._RUNTIME.clear()
    socket.setdefaulttimeout(30)
    test_surfaces()
    test_module_half_of_the_gate()
    test_secrets_never_fall_back()
    test_secret_startup()
    test_postgres_source()
    test_platform_database()
    test_deadline_through_boundary()
    test_env_gate()
    test_training_job_prepare()
    test_raw_transport_not_passed()
    test_evidence_surfaces()
    test_bindings_and_entry_points()
    test_boundary_request_validation()
    test_secret_write_is_json()
    test_rest_and_preview_contracts()
    test_postgres_preview_logic()
    test_boundary_deadline_edges()
    test_migrations_refused()
    test_sweep()
    test_front_relay_pinned()
    if (
        os.environ.get("FTFH027P4CB_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-B: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-B: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
