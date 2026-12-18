#!/usr/bin/env python3
"""FTF-H012-P5-F1 -- the API checks a dataset source's config at create, per source type.

From the FTF-H012-P5 review (QUEUE.md): a malformed `connection_config` was stored and refused
only at the ingestion start (422 `source_config_invalid`). Now:

- VALIDATE: `validate_s3_source_config`, `validate_postgres_source_config` and
  `validate_rest_source_config` accept exactly what the grant parsers accept (the certified
  FTF-H012 P1-P3 proofs' own configs) and refuse each malformed vector with the parser's own
  code: `source_config_invalid`, or `trace_time_range_invalid` for a trace time range. The
  grant parsers call them, so the two can never disagree: every vector gives the same verdict
  from the validator and from the parser with a valid credential.
- GATE: `create_dataset_source_connection` refuses a malformed config with
  `DatasetSourceConnectionConfigInvalidError` before anything is written: no secret-manager
  write, no row, no audit event. An absent config is still allowed; a type with no connector
  (`upload`) is not checked. A valid config is stored as before.
- ROUTE: the create route answers that refusal as 422 with the validator's own code, the same
  code the ingestion start answers for that config (moved earlier, same code), ahead of the
  generic 400 for other validation errors.
- OUTAGE (FTF-H012-F2): with the secret backend down (nothing listens) or failing (HTTP 500),
  create through the real route, the real CRUD create and the real secret manager client answers
  a typed 503 `secret_manager_unavailable`, never an untyped 500, and writes no row and no audit
  event; only the database session, the project authorization and the audit write are recorded.
- LEGACY: the ingestion start still parses the stored config (a config stored before this check
  is still refused there); the live proof is tests/integration/test_ftf_h012_p1_s3_ingestion.py.

Every fault is a runtime replacement or a change to a copy of the text; nothing on disk changes.

Run directly: uv run python3 tests/tasks/test_ftf_h012_p5_f1.py
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from packages.litellm_client.secret_manager_integration import (  # noqa: E402
    OpenBaoConfig,
    build_secret_ref,
)

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.datasets import dataset_source_connection_crud as crud  # noqa: E402
from app.datasets import dataset_source_connection_routes as routes  # noqa: E402
from app.datasets import source_postgres as pg  # noqa: E402
from app.datasets import source_rest as rest  # noqa: E402
from app.datasets import source_s3 as s3  # noqa: E402
from app.datasets.source_ingestion import SourceIngestionError  # noqa: E402

ROUTES = ROOT / "apps/api/app/datasets/dataset_source_connection_routes.py"
CRUD = ROOT / "apps/api/app/datasets/dataset_source_connection_crud.py"
SERVICE = ROOT / "apps/api/app/datasets/dataset_source_ingestion_service.py"

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{cid}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


# The certified FTF-H012 proofs' own valid configs and credentials.
S3_CONFIG: dict[str, Any] = {
    "endpoint": "https://s3.customer.example:9443",
    "region": "eu-west-1",
    "bucket": "corp-data",
    "prefix": "teams/a/",
}
S3_CREDENTIAL = json.dumps({"access_key_id": "AKIDEXAMPLE", "secret_access_key": "SECRETEXAMPLE"})
PG_CONFIG: dict[str, Any] = {
    "host": "10.20.0.5",
    "port": 5432,
    "database": "crm",
    "schema": "app",
    "table": "tickets",
    "columns": ["id", "subject", "team"],
    "key_column": "id",
    "filters": [{"column": "team", "op": "eq", "value": "a"}],
    "sslmode": "verify-full",
}
PG_CREDENTIAL = json.dumps({"username": "reader", "password": "pw-SECRET-77"})
API_CONFIG: dict[str, Any] = {
    "endpoint": "https://api.customer.example:8443/v2/conversations",
    "params": {"from": "2026-11-01", "to": "2026-11-30"},
    "records_field": "items",
    "cursor_field": "next",
    "cursor_param": "after",
    "page_size_param": "limit",
    "page_size": 50,
    "version_header": "X-Snapshot-Id",
    "auth_header": "Authorization",
    "fields": ["id", "messages", "label"],
}
TRACE_CONFIG: dict[str, Any] = {
    **API_CONFIG,
    "time_field": "at",
    "time_range": {"start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
    "time_params": {"start": "since", "end": "until"},
    "trace_schema": {
        "id": sorted(rest.TRACE_TYPES),
        "messages": sorted(rest.TRACE_TYPES),
        "label": sorted(rest.TRACE_TYPES),
        "at": "string",
    },
}
REST_CREDENTIAL = json.dumps({"value": "Bearer tok-SECRET-55"})

# source type -> (valid config, valid credential)
VALID: dict[str, tuple[dict[str, Any], str]] = {
    "s3": (S3_CONFIG, S3_CREDENTIAL),
    "minio": ({**S3_CONFIG, "endpoint": "http://minio.internal:9000"}, S3_CREDENTIAL),
    "database": (PG_CONFIG, PG_CREDENTIAL),
    "api": (API_CONFIG, REST_CREDENTIAL),
    "agent_traces": (TRACE_CONFIG, REST_CREDENTIAL),
    # every optional key present at once (record_key and the trace keys): accepted, not refused
    "production_conversations": ({**TRACE_CONFIG, "record_key": "id"}, REST_CREDENTIAL),
}


def _without(config: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in config.items() if k != key}


# (source type, label, malformed config)
MALFORMED: list[tuple[str, str, object]] = [
    ("s3", "not an object", ["endpoint"]),
    ("s3", "a missing region", _without(S3_CONFIG, "region")),
    ("s3", "an unknown key", {**S3_CONFIG, "extra": 1}),
    ("s3", "an endpoint with a path", {**S3_CONFIG, "endpoint": "https://s3.example/b"}),
    ("s3", "an endpoint with user info", {**S3_CONFIG, "endpoint": "https://u:p@s3.example"}),
    ("s3", "port 0", {**S3_CONFIG, "endpoint": "https://s3.example:0"}),
    ("s3", "a traversing prefix", {**S3_CONFIG, "prefix": "a/../b/"}),
    ("s3", "a root prefix", {**S3_CONFIG, "prefix": "/x"}),
    ("s3", "a bad bucket", {**S3_CONFIG, "bucket": "UPPER"}),
    ("minio", "a missing bucket", _without(S3_CONFIG, "bucket")),
    ("database", "a missing sslmode", _without(PG_CONFIG, "sslmode")),
    ("database", "raw SQL as the table", {**PG_CONFIG, "table": "t; DROP TABLE x"}),
    ("database", "plaintext", {**PG_CONFIG, "sslmode": "disable"}),
    ("database", "a port out of range", {**PG_CONFIG, "port": 70000}),
    ("database", "a port as text", {**PG_CONFIG, "port": "5432"}),
    ("database", "duplicate columns", {**PG_CONFIG, "columns": ["id", "id"]}),
    (
        "database",
        "a filter on a column not granted",
        {**PG_CONFIG, "filters": [{"column": "secret", "op": "eq", "value": "a"}]},
    ),
    ("api", "a plain http endpoint", {**API_CONFIG, "endpoint": "http://api.example/v1"}),
    ("api", "an endpoint with a query", {**API_CONFIG, "endpoint": "https://api.example/v1?a=1"}),
    ("api", "a page size of 0", {**API_CONFIG, "page_size": 0}),
    ("api", "the cursor param among the fixed params", {**API_CONFIG, "cursor_param": "from"}),
    ("api", "one header for both", {**API_CONFIG, "version_header": "Authorization"}),
    ("api", "a missing records field", _without(API_CONFIG, "records_field")),
    ("agent_traces", "no approved fields", {**TRACE_CONFIG, "fields": None}),
    ("agent_traces", "no time scope", _without(TRACE_CONFIG, "time_field")),
    ("production_conversations", "an unknown key", {**TRACE_CONFIG, "x": 1}),
    # Pre-review round 1: shapes that once escaped as a TypeError (500) or a bare ValueError
    # (400) instead of the typed refusal.
    ("database", "sslmode as a list", {**PG_CONFIG, "sslmode": ["verify-full"]}),
    ("database", "sslmode as an object", {**PG_CONFIG, "sslmode": {}}),
    (
        "database",
        "a filter op as a list",
        {**PG_CONFIG, "filters": [{"column": "team", "op": ["eq"], "value": "a"}]},
    ),
    (
        "database",
        "a filter op as an object",
        {**PG_CONFIG, "filters": [{"column": "team", "op": {}, "value": "a"}]},
    ),
    ("s3", "an unclosed IPv6 bracket", {**S3_CONFIG, "endpoint": "https://[::1"}),
    ("minio", "an unclosed IPv6 bracket", {**S3_CONFIG, "endpoint": "http://[::1"}),
]


# (source type, label, config, the specific code both the create check and the parser give)
SPECIFIC: list[tuple[str, str, object, str]] = [
    (
        "agent_traces",
        "a range that ends before it starts",
        {
            **TRACE_CONFIG,
            "time_range": {
                "start": TRACE_CONFIG["time_range"]["end"],
                "end": TRACE_CONFIG["time_range"]["start"],
            },
        },
        "trace_time_range_invalid",
    ),
    (
        "production_conversations",
        "an empty range",
        {
            **TRACE_CONFIG,
            "time_range": {
                "start": TRACE_CONFIG["time_range"]["start"],
                "end": TRACE_CONFIG["time_range"]["start"],
            },
        },
        "trace_time_range_invalid",
    ),
    (
        "agent_traces",
        "a range longer than the maximum",
        {
            **TRACE_CONFIG,
            "time_range": {"start": "2020-01-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        },
        "trace_time_range_invalid",
    ),
    (
        "agent_traces",
        "a range with no time zone",
        {
            **TRACE_CONFIG,
            "time_range": {"start": "2026-11-01T00:00:00", "end": "2026-12-01T00:00:00"},
        },
        "trace_time_range_invalid",
    ),
    (
        "agent_traces",
        "a range that is not an object",
        {**TRACE_CONFIG, "time_range": ["2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z"]},
        "trace_time_range_invalid",
    ),
    (
        "production_conversations",
        "a range with an extra key",
        {**TRACE_CONFIG, "time_range": {**TRACE_CONFIG["time_range"], "step": "1d"}},
        "trace_time_range_invalid",
    ),
]


def _parse(source_type: str, config: object, credential: str) -> object:
    if source_type in s3.S3_SOURCE_TYPES:
        return s3.parse_s3_source_grant(config, credential)
    if source_type in pg.POSTGRES_SOURCE_TYPES:
        return pg.parse_postgres_source_grant(config, credential)
    return rest.parse_rest_source_grant(config, credential, source_type=source_type)


def _code(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except crud.DatasetSourceConnectionConfigInvalidError as exc:
        return f"invalid:{exc}"
    except SourceIngestionError as exc:
        return exc.code
    return None


def validate_problems() -> list[str]:
    found: list[str] = []
    for source_type, (valid, credential) in VALID.items():
        code = _code(partial(crud.validate_connection_config, source_type, valid))
        if code is not None:
            found.append(f"{source_type}: the valid config is refused ({code})")
        parsed = _code(partial(_parse, source_type, valid, credential))
        if parsed is not None:
            found.append(f"{source_type}: the parser refuses the valid config ({parsed})")
    vectors = [(t, label, c, "source_config_invalid") for t, label, c in MALFORMED] + SPECIFIC
    for source_type, label, malformed, expected in vectors:
        code = _code(partial(crud.validate_connection_config, source_type, malformed))
        if code != f"invalid:{expected}":
            found.append(f"{source_type} {label}: the create check gave {code}, not {expected}")
        parsed = _code(partial(_parse, source_type, malformed, VALID[source_type][1]))
        if parsed != expected:
            found.append(f"{source_type} {label}: the parser gave {parsed}, not {expected}")
    # A type with no connector is not checked here, and neither is a type spelled any other way
    # than exactly (the schema refuses those): the match is on the value as written.
    for source_type in (
        "upload",
        "github_repository",
        "S3",
        " minio",
        "Database",
        "API ",
        "Agent_traces",
    ):
        code = _code(partial(crud.validate_connection_config, source_type, {"x": 1}))
        if code is not None:
            found.append(f"{source_type}: a type with no connector is checked ({code})")
    return found


class _Session:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    def flush(self) -> None:
        pass


class _Context:
    organization_id = uuid.UUID("00000000-0000-4000-8000-000000000001")


def _create(source_type: str, config: object) -> tuple[str | None, list[str]]:
    """Run the real create with its database authorization, secret write and audit write
    recorded instead of performed; return (refusal or None, what was written)."""
    written: list[str] = []
    saved = (
        crud._authorize_project_or_raise,
        crud._store_credential_and_config,
        crud.write_audit_event,
    )

    def store(**kwargs: Any) -> tuple[str | None, str | None]:
        written.append("secret")
        ref = build_secret_ref(mount="secret", path="dataset-sources/x", field="credential")
        cfg = build_secret_ref(mount="secret", path="dataset-sources/x", field="config_json")
        return (ref if kwargs["credential"] else None), (
            cfg if kwargs["connection_config"] is not None else None
        )

    crud._authorize_project_or_raise = lambda *a, **k: None
    crud._store_credential_and_config = store
    crud.write_audit_event = lambda *a, **k: written.append("audit")  # type: ignore[assignment]
    session = _Session()
    try:
        crud.create_dataset_source_connection(
            session,  # type: ignore[arg-type]  # type: ignore[assignment]
            _Context(),  # type: ignore[arg-type]  # type: ignore[assignment]
            project_id=uuid.uuid4(),
            source_type=source_type,
            display_name="p5-f1",
            allowed_purposes=["training"],
            security_classification="internal",
            credential="c",
            connection_config=config,  # type: ignore[arg-type]  # type: ignore[assignment]
            secret_manager_config=None,
            actor=crud.ActorInfo(actor_type="user", actor_id="u", request_id="r"),
        )
        refusal = None
    except crud.DatasetSourceConnectionConfigInvalidError as exc:
        refusal = str(exc)
    finally:
        (
            crud._authorize_project_or_raise,
            crud._store_credential_and_config,
            crud.write_audit_event,
        ) = saved
    written += ["row"] * len(session.added)
    return refusal, written


def gate_problems() -> list[str]:
    found: list[str] = []
    for source_type, label, config in MALFORMED[::5]:
        refusal, written = _create(source_type, config)
        if refusal != "source_config_invalid" or written:
            found.append(f"{source_type} {label}: create gave {refusal}, wrote {written}")
    for source_type, label, config, expected in SPECIFIC[::2]:
        refusal, written = _create(source_type, config)
        if refusal != expected or written:
            found.append(f"{source_type} {label}: create gave {refusal}, wrote {written}")
    for source_type, (config, _) in VALID.items():
        refusal, written = _create(source_type, config)
        if refusal is not None or written != ["secret", "audit", "row"]:
            found.append(f"{source_type}: the valid create gave {refusal}, wrote {written}")
    refusal, written = _create("s3", None)
    if refusal is not None or "secret" not in written:
        found.append(f"an absent config: {refusal}, {written}")
    refusal, written = _create("upload", {"anything": True})
    if refusal is not None:
        found.append(f"upload is checked: {refusal}")
    return found


def route_problems(routes: str, crud_text: str, service: str) -> list[str]:
    found: list[str] = []
    mapped = (
        "        except DatasetSourceConnectionConfigInvalidError as exc:\n"
        "            # FTF-H012-P5-F1: the validator's own code (source_config_invalid or\n"
        "            # trace_time_range_invalid), exactly what the ingestion start answers"
        " for the same\n"
        "            # config; nothing was stored.\n"
        "            raise HTTPException(status_code=422, detail=str(exc)) from exc\n"
        "        except ValueError as exc:\n"
        "            raise HTTPException(status_code=400, detail=str(exc)) from exc\n"
        "        return JSONResponse(body, status_code=201)"
    )
    if routes.count(mapped) != 1:
        found.append("the create route does not map the refusal to 422 ahead of the 400")
    gate = (
        "    if connection_config is not None:\n"
        "        validate_connection_config(source_type, connection_config)\n"
    )
    at = crud_text.find(gate)
    store = crud_text.find("    credential_ref, config_ref = _store_credential_and_config(")
    if at < 0 or store < 0 or at > store:
        found.append("the create check does not run before the secret write")
    for parser in (
        "parse_s3_source_grant(",
        "parse_postgres_source_grant(",
        "parse_rest_source_grant(",
    ):
        if parser not in service:
            found.append(f"the ingestion start no longer parses with {parser}")
    return found


TEXT_FAULTS: list[tuple[str, str, str, str]] = [
    (
        "routes",
        "the refusal left to the generic 400",
        r"status_code=422, detail=str\(exc\)\) from exc\n        except ValueError",
        "status_code=400, detail=str(exc)) from exc\n        except ValueError",
    ),
    (
        "routes",
        "the specific code replaced by the generic one at create",
        r"status_code=422, detail=str\(exc\)\) from exc\n        except ValueError",
        'status_code=422, detail="source_config_invalid") from exc\n        except ValueError',
    ),
    (
        "crud",
        "the check after the secret write",
        r"    if connection_config is not None:\n"
        r"        validate_connection_config\(source_type, connection_config\)\n",
        "",
    ),
    (
        "service",
        "the ingestion start no longer parsing the s3 config",
        r"parse_s3_source_grant\(\*_config",
        "s3_noop(*_config",
    ),
]


class _Backend:
    """A secret backend on a real loopback socket (FTF-H012-F2). `answer(method, path, posts)`
    gives the status for each request (`posts` = data writes so far, this one included), or
    `answer=None` for a backend that is down (nothing listens). The secret manager client, its
    requests, retries and errors are the real ones; every request is recorded."""

    def __init__(self, answer: Callable[[str, str, int], int] | None) -> None:
        import socket
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.requests: list[str] = []
        self.written: list[dict[str, Any]] = []  # the data of every KV write it received
        if answer is None:
            probe = socket.socket()
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
            probe.close()  # nothing listens on this port now
            self.server: ThreadingHTTPServer | None = None
            return
        seen = self.requests
        written = self.written
        script: Callable[[str, str, int], int] = answer

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if self.command == "POST" and raw:
                    written.append(json.loads(raw).get("data", {}))
                seen.append(f"{self.command} {self.path}")
                posts = sum(1 for r in seen if r.startswith("POST /v1/secret/data/"))
                status = script(self.command, self.path, posts)
                body = (
                    b""
                    if status == 204
                    else json.dumps(
                        {"data": {"version": 1}} if status < 400 else {"errors": ["internal"]}
                    ).encode()
                )
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = _answer

            def log_message(self, *_a: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def config(self) -> OpenBaoConfig:
        return OpenBaoConfig(address=f"http://127.0.0.1:{self.port}", token="t-not-secret")

    def close(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()

    def deletes(self) -> list[str]:
        return [r for r in self.requests if r.startswith("DELETE /v1/secret/metadata/")]

    def own_path(self) -> str | None:
        """The KV path this create read or wrote first (its own fresh path), if it reached one."""
        for request in self.requests:
            method, _, path = request.partition(" ")
            if method in ("GET", "POST") and path.startswith("/v1/secret/data/"):
                return path.removeprefix("/v1/secret/data/")
        return None


def _kv(fail_post_from: int | None = None, delete: int = 204) -> Callable[[str, str, int], int]:
    """A KV v2 backend: an absent path reads 404, a data write answers 200 until the
    `fail_post_from`-th one (500 from then on), a metadata delete answers `delete`."""

    def answer(method: str, path: str, posts: int) -> int:
        if method == "GET":
            return 404
        if method == "POST" and path.startswith("/v1/secret/data/"):
            return 500 if fail_post_from is not None and posts >= fail_post_from else 200
        if method == "DELETE" and path.startswith("/v1/secret/metadata/"):
            return delete
        return 400

    return answer


class _Warnings(logging.Handler):
    """The clean-up warnings the CRUD logs (FTF-H012-F5: none when nothing was stored)."""

    def __init__(self, into: list[str]) -> None:
        super().__init__(level=logging.WARNING)
        self.into = into

    def emit(self, record: logging.LogRecord) -> None:
        self.into.append(record.getMessage())


class _FailingFlush(_Session):
    def flush(self) -> None:
        raise RuntimeError("the row write failed")


class _FailingAuditFlush(_Session):
    """The row flush passes; the next one (the audit row's) fails."""

    def __init__(self) -> None:
        super().__init__()
        self.flushes = 0

    def flush(self) -> None:
        self.flushes += 1
        if self.flushes > 1:
            raise RuntimeError("the audit write failed")


class _ConstraintFlush(_Session):
    """The row insert refused by a named constraint, as psycopg reports it (`orig.diag`)."""

    def __init__(self, constraint: str) -> None:
        super().__init__()
        self.constraint = constraint

    def flush(self) -> None:
        from types import SimpleNamespace

        from sqlalchemy.exc import IntegrityError

        orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=self.constraint))
        raise IntegrityError("INSERT", {}, orig)  # type: ignore[arg-type]


class _InterruptedFlush(_Session):
    def flush(self) -> None:
        raise KeyboardInterrupt


UNAVAILABLE = (503, {"detail": "secret_manager_unavailable"})


def outage_problems() -> list[str]:
    """FTF-H012-F2: create, through the real route, the real CRUD create and the real secret
    manager client, with the secret backend down or failing. Only the database session, the
    project authorization and the audit write are recorded instead of performed. A backend
    failure is a typed 503 `secret_manager_unavailable`, never an untyped 500; nothing is
    written, and whatever the create stored before it failed is deleted (its own path)."""
    import contextlib

    found: list[str] = []
    written: list[str] = []
    sessions: list[_Session] = []

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield sessions[-1]

    restores = [
        _swap(routes, "tenant_scoped_session_for", session_for),
        _swap(crud, "_authorize_project_or_raise", lambda *a, **k: None),
        _swap(crud, "write_audit_event", lambda *a, **k: written.append("audit")),
    ]
    org, project = uuid.UUID(int=40), uuid.UUID(int=41)
    prefix = f"DELETE /v1/secret/metadata/dataset-sources/{org}/"
    # (label, backend, session, expected answer, the create's own path deleted, body changes)
    cases: list[tuple[str, Any, _Session, tuple[int, Any], bool, dict[str, Any]]] = [
        ("down (nothing listens)", None, _Session(), UNAVAILABLE, False, {}),
        # FTF-H012-F5: no field write completed, so nothing to remove: no delete, no warning
        (
            "failing every request (HTTP 500)",
            lambda m, p, n: 500,
            _Session(),
            UNAVAILABLE,
            False,
            {},
        ),
        (
            "refusing the Factory's token (HTTP 403)",
            lambda m, p, n: 403,
            _Session(),
            UNAVAILABLE,
            False,
            {},
        ),
        (
            "the credential stored, the config write refused",
            _kv(fail_post_from=2),
            _Session(),
            UNAVAILABLE,
            True,
            {},
        ),
        (
            "...and the clean-up refused too (the create's own error stands)",
            _kv(fail_post_from=2, delete=500),
            _Session(),
            UNAVAILABLE,
            True,
            {},
        ),
        ("both stored, the row write failing", _kv(), _FailingFlush(), (500, None), True, {}),
        (
            "the credential alone stored, the row write failing",
            _kv(),
            _FailingFlush(),
            (500, None),
            True,
            {"connection_config": None},
        ),
        (
            "the config alone stored, the row write failing",
            _kv(),
            _FailingFlush(),
            (500, None),
            True,
            {"credential": None},
        ),
        (
            "both stored, the row write failing, the clean-up refused (the 500 stands)",
            _kv(delete=500),
            _FailingFlush(),
            (500, None),
            True,
            {},
        ),
        (
            "both stored, the audit row's write failing",
            _kv(),
            _FailingAuditFlush(),
            (500, None),
            True,
            {},
        ),
        (
            "the display name taken (FTF-H012-F3: 409, as target create answers it)",
            _kv(),
            _ConstraintFlush("uq_dataset_source_connections_project_id_display_name"),
            (409, {"detail": "display_name_taken"}),
            True,
            {},
        ),
        (
            "another constraint refusing the row (still a server error, never a conflict)",
            _kv(),
            _ConstraintFlush("ck_dataset_source_connections_source_type"),
            (500, None),
            True,
            {},
        ),
        (
            "nothing to store, the row write failing (no delete: nothing was written)",
            _kv(),
            _FailingFlush(),
            (500, None),
            False,
            {"connection_config": None, "credential": None},
        ),
    ]
    try:
        for label, answer, session, expected, cleaned, change in cases:
            backend = _Backend(answer)
            sessions.append(session)
            written.clear()
            app = FastAPI()
            app.include_router(
                routes.build_dataset_source_connection_router(
                    lambda: None,  # type: ignore[arg-type,return-value]
                    principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                    role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                    secret_manager_config_factory=backend.config,
                )
            )
            client = TestClient(app, raise_server_exceptions=False)
            warned: list[str] = []
            capture = _Warnings(warned)
            crud_logger = logging.getLogger(crud.__name__)
            crud_logger.addHandler(capture)
            try:
                reply = client.post(
                    f"/api/v1/organizations/{org}/projects/{project}/dataset-sources",
                    # a None in `change` leaves that field out of the request
                    json={k: v for k, v in {**_REQUEST, **change}.items() if v is not None},
                )
            finally:
                backend.close()
                crud_logger.removeHandler(capture)
            if not cleaned and warned:
                found.append(f"backend {label}: a clean-up warning with nothing stored ({warned})")
            try:
                body = reply.json()
            except ValueError:
                body = None  # an untyped server error is not JSON
            if (reply.status_code, body) != expected:
                found.append(f"backend {label}: {reply.status_code} {reply.text[:120]}")
            # a session whose flush fails is rolled back by its caller: only a plain one stays empty
            if type(session) is _Session and (written or session.added):
                found.append(f"backend {label}: wrote {len(session.added)} row(s), {written}")
            deletes = backend.deletes()
            own = backend.own_path()
            exact = f"DELETE /v1/secret/metadata/{own}"
            if cleaned and not (
                deletes
                and own
                and own.startswith(prefix[len("DELETE /v1/secret/metadata/") :])
                and all(d == exact for d in deletes)
            ):
                found.append(
                    f"backend {label}: its own stored path ({own}) was not the one deleted "
                    f"({deletes})"
                )
            if not cleaned and deletes:
                found.append(f"backend {label}: a delete with nothing stored ({deletes})")
            if answer is not None and not backend.requests and change.get("credential", 1):
                found.append(f"backend {label}: the secret manager was never asked")
        # FTF-H012-F5: the create returned, then the caller's COMMIT failed: the route removes the
        # secrets the create stored (dataset source and target connection alike); the error stands
        from sqlalchemy.exc import OperationalError as _CommitLost

        # FTF-H012-F6/F7: the route's first session is the create's, whose COMMIT raises; any later
        # one is the fresh check of the create's transaction status (`pg_xact_status`), answered
        # in turn from probe["statuses"]. The create's transaction id is TXID, read from the
        # create's own session.
        from app.db import transaction_outcome as txo
        from app.target_connectors import target_application_connection_crud as tcrud
        from app.target_connectors import target_application_connection_routes as troutes

        TXID = 4242
        probe: dict[str, Any] = {"statuses": [], "fails": False, "opened": 0, "asked": 0}
        opened = [0]
        read_from: list[Any] = []

        def transaction_id_of(session: Any) -> int:
            read_from.append(session)
            return TXID

        class _Probe:
            def execute(self, statement: Any, params: Any = None) -> Any:
                if probe["fails"]:
                    raise _CommitLost("SELECT", {}, Exception("connection refused"))
                if "pg_xact_status" not in str(statement) or params != {"transaction_id": TXID}:
                    raise AssertionError(f"an unexpected check: {statement} {params}")
                probe["asked"] += 1
                answers = probe["statuses"]
                status = answers.pop(0) if len(answers) > 1 else answers[0]
                return SimpleNamespace(scalar=lambda: status)

        def commit_fails(_factory: Any, _ctx: Any) -> Any:
            opened[0] += 1
            first = opened[0] == 1

            @contextlib.contextmanager
            def session_scope() -> Any:
                if not first:
                    probe["opened"] += 1
                    yield _Probe()
                    return
                yield sessions[-1]
                raise _CommitLost("COMMIT", {}, Exception("connection lost at commit"))

            return session_scope()

        dataset_path = f"/api/v1/organizations/{org}/projects/{project}/dataset-sources"
        target_path = f"/api/v1/organizations/{org}/projects/{project}/target-connections"
        target_body = {
            "connector_type": "github",
            "display_name": "h012-f5",
            "repository_identity": "acme/widgets",
            "repository_url_redacted": "https://github.com/acme/widgets",
            "credential": "ghp_x",
        }
        no_secrets = {
            k: v for k, v in _REQUEST.items() if k not in ("credential", "connection_config")
        }
        credential_only = {k: v for k, v in _REQUEST.items() if k != "connection_config"}
        from types import SimpleNamespace

        dataset_prefix, target_prefix = f"dataset-sources/{org}/", f"target-connections/{org}/"
        aborted, committed = ["aborted"], ["committed"]
        # (label, routes, path, body, own path prefix, deleted?, statuses answered, check fails)
        for which, module, path, body_json, prefix_of, cleaned, statuses, check_fails in (
            (
                "dataset source",
                routes,
                dataset_path,
                _REQUEST,
                dataset_prefix,
                True,
                aborted,
                False,
            ),
            (
                "dataset source, credential only",
                routes,
                dataset_path,
                credential_only,
                dataset_prefix,
                True,
                aborted,
                False,
            ),
            (
                "dataset source, no secrets",
                routes,
                dataset_path,
                no_secrets,
                "",
                False,
                aborted,
                False,
            ),
            (
                "dataset source, COMMIT raised after committing (the row exists)",
                routes,
                dataset_path,
                _REQUEST,
                dataset_prefix,
                False,
                committed,
                False,
            ),
            (
                "dataset source, the commit check itself fails",
                routes,
                dataset_path,
                _REQUEST,
                dataset_prefix,
                False,
                aborted,
                True,
            ),
            (
                "target connection",
                troutes,
                target_path,
                target_body,
                target_prefix,
                True,
                aborted,
                False,
            ),
            (
                "target connection, COMMIT raised after committing (the row exists)",
                troutes,
                target_path,
                target_body,
                target_prefix,
                False,
                committed,
                False,
            ),
            (
                "target connection, the commit check itself fails",
                troutes,
                target_path,
                target_body,
                target_prefix,
                False,
                aborted,
                True,
            ),
            # FTF-H012-F7: still committing when first asked, then committed: kept, never removed
            (
                "dataset source, COMMIT still in progress, then committed",
                routes,
                dataset_path,
                _REQUEST,
                dataset_prefix,
                False,
                ["in progress", "in progress", "committed"],
                False,
            ),
            (
                "target connection, COMMIT still in progress, then committed",
                troutes,
                target_path,
                target_body,
                target_prefix,
                False,
                ["in progress", "committed"],
                False,
            ),
            # ... still in progress after every retry: unknown, kept (and logged)
            (
                "dataset source, COMMIT still in progress after the retries",
                routes,
                dataset_path,
                _REQUEST,
                dataset_prefix,
                False,
                ["in progress"],
                False,
            ),
            # ... in progress, then aborted: removed
            (
                "target connection, COMMIT in progress, then aborted",
                troutes,
                target_path,
                target_body,
                target_prefix,
                True,
                ["in progress", "aborted"],
                False,
            ),
            # ... a NULL status (the id too old or wrapped): unknown, kept (and logged)
            (
                "target connection, no status for the id",
                troutes,
                target_path,
                target_body,
                target_prefix,
                False,
                [None],
                False,
            ),
        ):
            opened[0] = 0
            read_from.clear()
            probe.update(statuses=list(statuses), fails=check_fails, opened=0, asked=0)
            unknown = check_fails or statuses[-1] not in ("committed", "aborted")
            backend = _Backend(_kv())
            sessions.append(_Session())
            commit_undo = [
                _swap(module, "tenant_scoped_session_for", commit_fails),
                _swap(crud, "current_transaction_id", transaction_id_of),
                _swap(tcrud, "current_transaction_id", transaction_id_of),
                _swap(txo, "IN_PROGRESS_WAIT_SECONDS", 0.0),
                _swap(tcrud, "_authorize_project_or_raise", lambda *a, **k: None),
                _swap(tcrud, "write_audit_event", lambda *a, **k: None),
            ]
            builder = (
                module.build_dataset_source_connection_router
                if module is routes
                else module.build_target_application_connection_router
            )
            app = FastAPI()
            app.include_router(
                builder(
                    lambda: None,
                    principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                    role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                    secret_manager_config_factory=backend.config,
                )
            )
            warned_commit: list[str] = []
            commit_capture = _Warnings(warned_commit)
            loggers = [logging.getLogger(crud.__name__), logging.getLogger(tcrud.__name__)]
            for one in loggers:
                one.addHandler(commit_capture)
            try:
                reply = TestClient(app, raise_server_exceptions=False).post(path, json=body_json)
            finally:
                for restore_one in commit_undo:
                    restore_one()
                for one in loggers:
                    one.removeHandler(commit_capture)
                backend.close()
            own = backend.own_path()
            stored_and_removed = (
                own is not None
                and own.startswith(prefix_of)
                and bool(backend.written)
                and backend.deletes() == [f"DELETE /v1/secret/metadata/{own}"]
            )
            nothing_to_remove = not backend.requests and not warned_commit
            # FTF-H012-F6/F7: committed, still in progress after the retries, or a check that
            # could not tell keeps what was stored (an unknown outcome logged); the answer is the
            # COMMIT's own error either way. The status is asked once per answer up to the last
            # one (in progress is asked again, at most IN_PROGRESS_RETRIES times), from the id
            # read on the create's own session.
            kept = (
                own is not None
                and own.startswith(prefix_of)
                and bool(backend.written)
                and backend.deletes() == []
                and probe["opened"] == 1
                and len(warned_commit) == (1 if unknown else 0)
            )
            asked_as_expected = not prefix_of or (
                read_from == [sessions[-1]]
                and (
                    check_fails
                    or probe["asked"]
                    == (
                        txo.IN_PROGRESS_RETRIES + 1
                        if statuses == ["in progress"]
                        else len(statuses)
                    )
                )
            )
            if (
                reply.status_code != 500
                or not asked_as_expected
                or not (
                    (stored_and_removed and probe["opened"] == 1)
                    if cleaned
                    else (kept if prefix_of else nothing_to_remove and probe["opened"] == 0)
                )
            ):
                found.append(
                    f"{which}: a failed COMMIT after create: {reply.status_code}, stored at {own}, "
                    f"deletes {backend.deletes()}, warnings {warned_commit}, "
                    f"checks {probe['opened']}, statuses asked {probe['asked']}"
                )
        # the store's own guards: nothing supplied stores nothing (even with no secret manager);
        # a value supplied with no secret manager is refused, never written in plaintext
        refs = crud._store_credential_and_config(
            secret_manager_config=None,
            organization_id=org,
            connection_id=uuid.uuid4(),
            credential=None,
            connection_config=None,
        )
        if refs != (None, None):
            found.append(f"nothing supplied, no secret manager: {refs}")
        for supplied in (
            {"credential": "c", "connection_config": None},
            {"credential": None, "connection_config": {"a": 1}},
        ):
            try:
                crud._store_credential_and_config(
                    secret_manager_config=None,
                    organization_id=org,
                    connection_id=uuid.uuid4(),
                    **supplied,
                )
                found.append(f"a value with no secret manager was not refused ({sorted(supplied)})")
            except crud.DatasetSourceConnectionConfigurationError:
                pass
        # the discard helpers: remove only what a connection holds, and only with a secret manager

        discarded: list[str] = []
        real_secrets, real_credential = crud._discard_secrets, tcrud._discard_credential

        @contextlib.contextmanager
        def aborted_scope() -> Any:  # the fresh check reads the create's transaction aborted
            probe.update(statuses=["aborted"], fails=False)
            yield _Probe()

        undo_probe = [
            _swap(crud, "current_transaction_id", transaction_id_of),
            _swap(tcrud, "current_transaction_id", transaction_id_of),
        ]
        crud._discard_secrets = lambda _c, o, i: discarded.append(f"dataset {o}/{i}")  # type: ignore[assignment]
        tcrud._discard_credential = lambda _c, ref: discarded.append(f"target {ref}")  # type: ignore[assignment]
        config = OpenBaoConfig(address="http://bao.invalid", token="t")
        try:
            for which, call, held, cfg, expect_call in (
                (
                    "dataset, credential only",
                    crud.discard_connection_secrets,
                    {"credential_secret_ref": "c", "connection_config_encrypted_ref": None},
                    config,
                    True,
                ),
                (
                    "dataset, config only",
                    crud.discard_connection_secrets,
                    {"credential_secret_ref": None, "connection_config_encrypted_ref": "k"},
                    config,
                    True,
                ),
                (
                    "dataset, nothing held",
                    crud.discard_connection_secrets,
                    {"credential_secret_ref": None, "connection_config_encrypted_ref": None},
                    config,
                    False,
                ),
                (
                    "dataset, no secret manager",
                    crud.discard_connection_secrets,
                    {"credential_secret_ref": "c", "connection_config_encrypted_ref": "k"},
                    None,
                    False,
                ),
                (
                    "target, credential held",
                    tcrud.discard_connection_credential,
                    {"credential_secret_ref": "ref-1"},
                    config,
                    True,
                ),
                (
                    "target, nothing held",
                    tcrud.discard_connection_credential,
                    {"credential_secret_ref": None},
                    config,
                    False,
                ),
                (
                    "target, no secret manager",
                    tcrud.discard_connection_credential,
                    {"credential_secret_ref": "ref-1"},
                    None,
                    False,
                ),
            ):
                discarded.clear()
                row_like = SimpleNamespace(organization_id=org, id=uuid.uuid4(), **held)
                held_by = (
                    crud.created_connection_secrets(row_like, None)  # type: ignore[arg-type]
                    if call is crud.discard_connection_secrets
                    else tcrud.created_connection_credential(row_like, None)  # type: ignore[arg-type]
                )
                call(cfg, held_by, fresh_session=aborted_scope)  # type: ignore[arg-type]
                if bool(discarded) != expect_call or len(discarded) > 1:
                    found.append(f"discard helper, {which}: {discarded}")
        finally:
            crud._discard_secrets, tcrud._discard_credential = real_secrets, real_credential
            for restore_probe in undo_probe:
                restore_probe()
        # FTF-H012-F3: another constraint's refusal propagates as itself (never swallowed into a
        # different server error)
        from sqlalchemy.exc import IntegrityError

        backend = _Backend(_kv())
        sessions.append(_ConstraintFlush("ck_dataset_source_connections_source_type"))
        app = FastAPI()
        app.include_router(
            routes.build_dataset_source_connection_router(
                lambda: None,  # type: ignore[arg-type,return-value]
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                secret_manager_config_factory=backend.config,
            )
        )
        propagated: str | None = None
        try:
            TestClient(app, raise_server_exceptions=True).post(
                f"/api/v1/organizations/{org}/projects/{project}/dataset-sources", json=_REQUEST
            )
        except IntegrityError:
            propagated = "IntegrityError"
        except Exception as exc:  # noqa: BLE001 -- any other error is the finding
            propagated = type(exc).__name__
        finally:
            backend.close()
        if propagated != "IntegrityError":
            found.append(f"another constraint's refusal surfaced as {propagated}")
        # FTF-H012-F5: the create's typed refusals keep their answers through the new cleanup
        # wrapper (nothing was created, so nothing is discarded)
        for refusal, answer in (
            (crud.ProjectNotFoundError("gone"), (404, "project_not_found")),
            (
                crud.DatasetSourceConnectionConfigurationError("no secret manager"),
                (503, "no secret manager"),
            ),
        ):

            def refuse(*_a: Any, _exc: Exception = refusal, **_k: Any) -> Any:
                raise _exc

            backend = _Backend(_kv())
            sessions.append(_Session())
            real_create = routes.create_dataset_source_connection
            routes.create_dataset_source_connection = refuse
            app = FastAPI()
            app.include_router(
                routes.build_dataset_source_connection_router(
                    lambda: None,  # type: ignore[arg-type,return-value]
                    principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                    role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                    secret_manager_config_factory=backend.config,
                )
            )
            try:
                reply = TestClient(app, raise_server_exceptions=False).post(
                    f"/api/v1/organizations/{org}/projects/{project}/dataset-sources",
                    json=_REQUEST,
                )
            finally:
                routes.create_dataset_source_connection = real_create
                backend.close()
            got = (
                reply.status_code,
                reply.json().get("detail")
                if "json" in reply.headers.get("content-type", "")
                else None,
            )
            if got != answer or backend.requests:
                found.append(
                    f"{type(refusal).__name__} answered {got} (requests {backend.requests})"
                )
        # FTF-H012-F4: a rename refused by the display-name unique constraint is 409; any other
        # constraint propagates as itself (the update's database work replaced by its refusal)
        from types import SimpleNamespace

        for constraint, wanted in (
            ("uq_dataset_source_connections_project_id_display_name", "409 display_name_taken"),
            ("ck_dataset_source_connections_security_classification", "IntegrityError"),
        ):

            def refused(*_a: Any, _name: str = constraint, **_k: Any) -> Any:
                orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=_name))
                raise IntegrityError("UPDATE", {}, orig)  # type: ignore[arg-type]

            restore = _swap(routes, "update_dataset_source_connection", refused)
            sessions.append(_Session())
            app = FastAPI()
            app.include_router(
                routes.build_dataset_source_connection_router(
                    lambda: None,  # type: ignore[arg-type,return-value]
                    principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                    role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                    secret_manager_config_factory=lambda: None,
                )
            )
            try:
                reply = TestClient(app, raise_server_exceptions=True).patch(
                    f"/api/v1/organizations/{org}/projects/{project}/dataset-sources/"
                    f"{uuid.uuid4()}",
                    json={"display_name": "taken"},
                )
                renamed = f"{reply.status_code} {reply.json().get('detail')}"
            except IntegrityError:
                renamed = "IntegrityError"
            except Exception as exc:  # noqa: BLE001 -- any other error is the finding
                renamed = type(exc).__name__
            finally:
                restore()
            if renamed != wanted:
                found.append(f"a rename refused by {constraint}: {renamed}, not {wanted}")
        # ...and every other answer of the edit route, so the handler is pinned whole
        from app.auth.tenant_isolation_query_guards import TenantContextError

        def answer(outcome: Any) -> Callable[..., Any]:
            def edit(*_a: Any, **_k: Any) -> Any:
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome

            return edit

        for label, outcome, want in (
            ("an edit applied", "edited-row", (200, {"row": "edited-row"})),
            (
                "an unknown source",
                crud.DatasetSourceConnectionNotFoundError("x"),
                (404, {"detail": "not_found"}),
            ),
            ("no tenant context", TenantContextError("x"), (404, {"detail": "not_found"})),
            (
                "a revoked source",
                crud.DatasetSourceConnectionStateError("revoked"),
                (409, {"detail": "revoked"}),
            ),
            (
                "an invalid edit",
                ValueError("display_name too long"),
                (400, {"detail": "display_name too long"}),
            ),
        ):
            restores_edit = [
                _swap(routes, "update_dataset_source_connection", answer(outcome)),
                _swap(routes, "_serialize", lambda row: {"row": row}),
            ]
            app = FastAPI()
            app.include_router(
                routes.build_dataset_source_connection_router(
                    lambda: None,  # type: ignore[arg-type,return-value]
                    principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                    role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                    secret_manager_config_factory=lambda: None,
                )
            )
            try:
                reply = TestClient(app, raise_server_exceptions=False).patch(
                    f"/api/v1/organizations/{org}/projects/{project}/dataset-sources/"
                    f"{uuid.uuid4()}",
                    json={"display_name": "x"},
                )
                try:
                    answered = (reply.status_code, reply.json())
                except ValueError:
                    answered = (reply.status_code, None)
            finally:
                for undo in restores_edit:
                    undo()
            if answered != want:
                found.append(f"edit, {label}: {answered}, not {want}")
        # the same create with the backend up: stored and inserted with the request's own values
        backend = _Backend(_kv())
        sessions.append(_Session())
        written.clear()
        try:
            created = crud.create_dataset_source_connection(
                sessions[-1],  # type: ignore[arg-type]
                _Context(),  # type: ignore[arg-type]
                project_id=project,
                source_type="s3",
                display_name="h012-f2",
                allowed_purposes=["training"],
                security_classification="internal",
                credential=S3_CREDENTIAL,
                connection_config=S3_CONFIG,
                secret_manager_config=backend.config(),
                actor=crud.ActorInfo(actor_type="user", actor_id="u", request_id="r"),
            )
        finally:
            backend.close()
        stored = {k: v for data in backend.written for k, v in data.items()}
        if (
            created.display_name != "h012-f2"
            or stored.get("credential") != S3_CREDENTIAL
            or json.loads(str(stored.get("config_json"))) != S3_CONFIG
            or sessions[-1].added != [created]
            or written != ["audit"]
            or backend.deletes()
        ):
            found.append(
                f"backend up: {created.display_name} {sorted(stored)} {written} {backend.deletes()}"
            )
        # an interrupt (not an Exception) mid-create: its own path deleted, the interrupt re-raised
        backend = _Backend(_kv())
        sessions.append(_InterruptedFlush())
        interrupted = False
        try:
            crud.create_dataset_source_connection(
                sessions[-1],  # type: ignore[arg-type]
                _Context(),  # type: ignore[arg-type]
                project_id=project,
                source_type="s3",
                display_name="h012-f2",
                allowed_purposes=["training"],
                security_classification="internal",
                credential=S3_CREDENTIAL,
                connection_config=S3_CONFIG,
                secret_manager_config=backend.config(),
                actor=crud.ActorInfo(actor_type="user", actor_id="u", request_id="r"),
            )
        except KeyboardInterrupt:
            interrupted = True
        finally:
            backend.close()
        own = backend.own_path()
        if not interrupted or backend.deletes() != [f"DELETE /v1/secret/metadata/{own}"]:
            found.append(f"an interrupted create: {interrupted} {backend.deletes()}")
    finally:
        for restore in restores:
            restore()
    return found


_REQUEST: dict[str, Any] = {
    "source_type": "s3",
    "display_name": "h012-f2",
    "allowed_purposes": ["training"],
    "security_classification": "internal",
    "credential": S3_CREDENTIAL,
    "connection_config": S3_CONFIG,
}


def _swap(module: Any, name: str, replacement: Any) -> Callable[[], None]:
    saved = getattr(module, name)
    setattr(module, name, replacement)
    return lambda: setattr(module, name, saved)


def outcome_problems() -> list[str]:
    """FTF-H012-F7: `transaction_outcome` and `current_transaction_id` on stubbed sessions, one
    case per status branch (the live answers are in the 0500/04a01 integration proofs)."""
    import contextlib
    from types import SimpleNamespace

    from sqlalchemy.exc import OperationalError

    from app.db import transaction_outcome as txo

    found: list[str] = []
    log: dict[str, Any] = {}

    def scope(answers: list[Any], *, fails_open: bool = False, fails_query: bool = False) -> Any:
        @contextlib.contextmanager
        def fresh() -> Any:
            log["opened"] += 1
            if fails_open:
                raise OperationalError("connect", {}, Exception("refused"))

            class _S:
                def execute(self, statement: Any, params: Any) -> Any:
                    if fails_query:
                        raise OperationalError("SELECT", {}, Exception("permission denied"))
                    log["queries"].append((str(statement), params))
                    status = answers.pop(0) if len(answers) > 1 else answers[0]
                    return SimpleNamespace(scalar=lambda: status)

            yield _S()

        return fresh

    def outcome(answers: list[Any], txid: int | None = 7, **kw: Any) -> str:
        log.update(opened=0, queries=[], sleeps=[])
        return txo.transaction_outcome(
            scope(list(answers), **kw), txid, sleep=log["sleeps"].append
        ).value

    expected_query = (
        "SELECT pg_xact_status(CAST(CAST(:transaction_id AS text) AS xid8))",
        {"transaction_id": 7},
    )
    for label, answers, kw, want, queries in (
        ("committed", ["committed"], {}, "committed", 1),
        ("aborted", ["aborted"], {}, "aborted", 1),
        ("a NULL status (too old or wrapped)", [None], {}, "unknown", 1),
        ("an unexpected status", ["sub-committed"], {}, "unknown", 1),
        # only PostgreSQL's exact words count: anything else is unknown (kept), never coerced
        ("a status in another case", ["Committed"], {}, "unknown", 1),
        ("a padded status", [" aborted "], {}, "unknown", 1),
        ("in progress in another case", ["In Progress"], {}, "unknown", 1),
        ("in progress, then committed", ["in progress", "committed"], {}, "committed", 2),
        ("in progress, then aborted", ["in progress", "in progress", "aborted"], {}, "aborted", 3),
        ("in progress throughout", ["in progress"], {}, "unknown", txo.IN_PROGRESS_RETRIES + 1),
        ("the status query fails", ["aborted"], {"fails_query": True}, "unknown", 0),
        ("the fresh session fails to open", ["aborted"], {"fails_open": True}, "unknown", 0),
    ):
        got = outcome(answers, **kw)
        sleeps = max(queries - 1, 0)
        if (
            got != want
            or len(log["queries"]) != queries
            or any(q != expected_query for q in log["queries"])
            or log["sleeps"] != [txo.IN_PROGRESS_WAIT_SECONDS] * sleeps
            or log["opened"] != 1
        ):
            found.append(f"outcome, {label}: {got} after {log}")
    if outcome(["aborted"], txid=None) != "unknown" or log["opened"] != 0:
        found.append(f"outcome, no transaction id: asked anyway ({log})")
    if (txo.IN_PROGRESS_RETRIES, txo.IN_PROGRESS_WAIT_SECONDS) != (3, 0.2):
        found.append("the in-progress retries are not the ruled 3 x 200 ms")

    def bound(dialect: str, result: Any = 41, fails: str = "") -> Any:
        ran: list[str] = []

        def step(name: str) -> None:
            ran.append(name)
            if name == fails:
                raise OperationalError(name, {}, Exception("canceling statement"))

        class _Savepoint:
            def commit(self) -> None:
                step("RELEASE SAVEPOINT")

            def rollback(self) -> None:
                step("ROLLBACK TO SAVEPOINT")

        class _S:
            def get_bind(self) -> Any:
                return SimpleNamespace(dialect=SimpleNamespace(name=dialect))

            def begin_nested(self) -> Any:
                step("SAVEPOINT")
                return _Savepoint()

            def execute(self, statement: Any) -> Any:
                if str(statement) == "SELECT 1":  # the usable-transaction probe
                    step("SELECT 1")
                    return None
                ran.append(str(statement))
                if isinstance(result, Exception):
                    raise result
                return SimpleNamespace(scalar_one=lambda: result)

        return _S(), ran

    read = "SELECT txid_current()"
    session, ran = bound("postgresql")
    got_id = txo.current_transaction_id(session)
    if got_id != 41 or ran != ["SAVEPOINT", read, "RELEASE SAVEPOINT"]:
        found.append(f"transaction id on PostgreSQL, read under a savepoint: {got_id} {ran}")
    for other in ("sqlite", "PostgreSQL", " postgresql"):
        session, ran = bound(other)
        if txo.current_transaction_id(session) is not None or ran:
            found.append(f"transaction id on another database ({other!r}): read anyway ({ran})")
    failed_read = OperationalError("SELECT", {}, Exception("x"))
    session, ran = bound("postgresql", failed_read)
    got_id = txo.current_transaction_id(session)
    if got_id is not None or ran != ["SAVEPOINT", read, "ROLLBACK TO SAVEPOINT", "SELECT 1"]:
        found.append(f"transaction id: a failed read is not None, rolled back ({got_id} {ran})")
    # the savepoint's own statements failing may leave the transaction aborted: never absorbed
    # (a SAVEPOINT failure surfaces with the read: the probe then finds the transaction aborted)
    for fails, result in (
        ("SAVEPOINT", 41),
        ("RELEASE SAVEPOINT", 41),
        ("ROLLBACK TO SAVEPOINT", failed_read),
        ("SELECT 1", failed_read),
    ):
        session, ran = bound("postgresql", result, fails)
        try:
            got_id = txo.current_transaction_id(session)
            found.append(f"transaction id: a failed {fails} was absorbed ({got_id} {ran})")
        except OperationalError:
            pass
    return found


def _in_progress_as_aborted(
    fresh_session: Any, transaction_id: Any, **_k: Any
) -> Any:  # the fault: a COMMIT still in progress read as not committed
    from app.db import transaction_outcome as txo

    try:
        with fresh_session() as session:
            status = session.execute(txo._STATUS, {"transaction_id": transaction_id}).scalar()
    except Exception:  # noqa: BLE001 -- as the real one: an error is unknown
        return txo.Outcome.UNKNOWN
    if status in ("aborted", "in progress"):
        return txo.Outcome.ABORTED
    return txo.Outcome.COMMITTED if status == "committed" else txo.Outcome.UNKNOWN


def _aborted() -> Any:
    from app.db import transaction_outcome as txo

    return txo.Outcome.ABORTED


def outcome_faults() -> list[tuple[str, Callable[[], Callable[[], None]]]]:
    """FTF-H012-F7 faults, each checked against the route proof (`outage_problems`)."""
    from app.target_connectors import target_application_connection_crud as tcrud

    def both(name: str, value: Any) -> Callable[[], Callable[[], None]]:
        def apply() -> Callable[[], None]:
            undo = [_swap(crud, name, value), _swap(tcrud, name, value)]

            def restore_all() -> None:
                for restore in undo:
                    restore()

            return restore_all

        return apply

    return [
        ("in progress treated as aborted", both("transaction_outcome", _in_progress_as_aborted)),
        ("the status check skipped", both("transaction_outcome", lambda *a, **k: _aborted())),
    ]


def runtime_faults() -> list[tuple[str, Callable[[], Callable[[], None]]]]:
    return [
        (
            "the create check skipped",
            lambda: _swap(crud, "validate_connection_config", lambda *a: None),
        ),
        (
            "s3 not checked at create",
            lambda: _swap(crud, "validate_s3_source_config", lambda c: None),
        ),
        (
            "postgres not checked at create",
            lambda: _swap(crud, "validate_postgres_source_config", lambda c: None),
        ),
        (
            "rest not checked at create",
            lambda: _swap(crud, "validate_rest_source_config", lambda c, **k: None),
        ),
        (
            "the s3 validator not used by the parser",
            lambda: _swap(
                s3,
                "validate_s3_source_config",
                lambda c: (s3.S3Endpoint("https", "h", 443, "eu-west-1"), "corp-data", "teams/a/"),
            ),
        ),
        (
            "the postgres types not routed to their check",
            lambda: _swap(crud, "POSTGRES_SOURCE_TYPES", frozenset()),
        ),
        (
            "the trace types not routed to their check",
            lambda: _swap(crud, "REST_SOURCE_TYPES", frozenset({"api"})),
        ),
    ]


def main() -> int:
    found = validate_problems()
    check(
        "FTF-H012-P5-F1-VALIDATE",
        f"validators and parsers agree on every vector ({found[:3]})",
        not found,
    )
    found = gate_problems()
    check("FTF-H012-P5-F1-GATE", f"create refuses before any write ({found[:3]})", not found)
    found = outage_problems()
    check(
        "FTF-H012-F2-OUTAGE",
        f"create with the secret backend down or failing: typed 503, nothing written ({found})",
        not found,
    )
    texts = {
        "routes": ROUTES.read_text(encoding="utf-8"),
        "crud": CRUD.read_text(encoding="utf-8"),
        "service": SERVICE.read_text(encoding="utf-8"),
    }
    found = outcome_problems()
    check(
        "FTF-H012-F7",
        f"a COMMIT error is decided by the transaction's status, in-progress retried ({found})",
        not found,
    )
    for description, apply in outcome_faults():
        restore = apply()
        try:
            reported = outage_problems()
        finally:
            restore()
        check("FTF-H012-F7-FAULT", f"fault -> RED: {description} ({reported[:1]})", bool(reported))
    found = route_problems(texts["routes"], texts["crud"], texts["service"])
    check(
        "FTF-H012-P5-F1-ROUTE",
        f"422 at the route, check before the write, legacy parse kept ({found})",
        not found,
    )
    for which, description, pattern, replacement in TEXT_FAULTS:
        mutated, count = re.subn(pattern, replacement, texts[which])
        changed = {**texts, which: mutated}
        reported = (
            route_problems(changed["routes"], changed["crud"], changed["service"])
            if count == 1
            else []
        )
        check(
            "FTF-H012-P5-F1-FAULT",
            f"fault -> RED: {description} ({count} match; {reported[:1]})",
            count == 1 and bool(reported),
        )
    for description, apply in runtime_faults():
        restore = apply()
        try:
            reported = validate_problems() + gate_problems()
        finally:
            restore()
        check(
            "FTF-H012-P5-F1-FAULT", f"fault -> RED: {description} ({reported[:1]})", bool(reported)
        )
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H012-P5-F1: {len(FAILURES)} failure(s)")
        return 1
    print(
        "FTF-H012-P5-F1: all checks passed "
        f"({len(TEXT_FAULTS) + len(runtime_faults()) + len(outcome_faults())} faults RED)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
