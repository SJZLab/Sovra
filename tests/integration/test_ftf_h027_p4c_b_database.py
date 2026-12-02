#!/usr/bin/env python3
"""FTF-H027-P4c-B integration -- real Postgres connections through the private boundary.

Against a real Postgres server (the CI service container), with the process boundary
installed as a deployment installs it:

  data     a platform engine (`create_platform_engine`) declared on `data` connects, and
           the driver dialled the declared endpoint's validated address (`hostaddr`);
           undeclared, it is refused at creation with the content-free start-up error and a
           refusal event on `data`, before any connection;
  source   the Postgres trace source previews a real table when its host:port is declared
           on `source`, pinned the same way; undeclared (or declared only on `data`), it is
           `TraceSourceDestinationRefusedError` before any connection.

Needs SOVRA_DATABASE_URL (a role that may create a schema). Run as CI does:
  SOVRA_DATABASE_URL=postgresql+psycopg://...@localhost:5432/db \
    uv run python3 tests/integration/test_ftf_h027_p4c_b_database.py
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
import psycopg  # noqa: E402
from packages.security import boundary_database  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.datasets import (  # noqa: E402
    database_api_trace_source_contract_and_fail_closed_validation as trace,
)

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{cid}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c-b-db",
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


def main() -> int:
    raw = os.environ.get("SOVRA_DATABASE_URL")
    if not raw:
        print("SOVRA_DATABASE_URL is required")
        return 1
    # The boundary matches the host exactly as written; `localhost` would also resolve to
    # ::1, outside a 127.0.0.1/32 network, so the test names the IPv4 loopback itself.
    url = make_url(raw).set(host="127.0.0.1")
    port = url.port or 5432
    sa_url = url.render_as_string(hide_password=False)
    endpoint = {
        "name": "postgres",
        "scheme": "tcp",
        "host": "127.0.0.1",
        "port": port,
        "network": "127.0.0.1/32",
    }

    # -- data: the platform engine ------------------------------------------------------
    with _ProcessBoundary(_boundary(data=[endpoint])):
        engine = boundary_database.create_platform_engine(sa_url)
        try:
            with engine.connect() as conn:
                one = conn.execute(text("SELECT 1")).scalar()
                raw_conn: Any = conn.connection.dbapi_connection
                hostaddr = raw_conn.info.hostaddr
        finally:
            engine.dispose()
    check(
        "FTF-H027-P4C-B-DATA",
        f"declared on data: the platform engine connects, dialling the pinned address "
        f"({one}, hostaddr={hostaddr})",
        one == 1 and hostaddr == "127.0.0.1",
    )
    for label, boundary in (
        ("nothing declared", _boundary()),
        ("declared only on source", _boundary(source=[endpoint])),
    ):
        with _ProcessBoundary(boundary):
            events_before = len(pb.refusal_events())
            try:
                boundary_database.create_platform_engine(sa_url)
                outcome: object = "created"
            except Exception as exc:  # noqa: BLE001 -- the outcome under test
                outcome = exc
            events = pb.refusal_events()[events_before:]
        check(
            "FTF-H027-P4C-B-DATA",
            f"{label}: the platform engine is refused at creation, content-free, with one "
            f"refusal event on data ({outcome!r}, {events})",
            type(outcome) is boundary_database.PlatformDatabaseNotPermittedError
            and "127.0.0.1" not in str(outcome)
            and len(events) == 1
            and events[0][0] == "data",
        )

    # -- source: the Postgres trace source ------------------------------------------------
    schema = f"p4cb_{uuid.uuid4().hex[:8]}"
    conninfo = (
        f"host=127.0.0.1 port={port} dbname={url.database} user={url.username} "
        f"password={url.password}"
    )
    with psycopg.connect(conninfo, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
        admin.execute(f'CREATE TABLE "{schema}".traces (id integer PRIMARY KEY, body text)')
        admin.execute(f"INSERT INTO \"{schema}\".traces VALUES (1, 'a'), (2, 'b')")
    try:
        config = trace.PostgresSourceConfig(
            conninfo=conninfo,
            schema=schema,
            table="traces",
            columns=("id", "body"),
            stable_key_column="id",
        )
        with _ProcessBoundary(_boundary(source=[endpoint])):
            routed = trace.validate_and_preview_postgres_source(config)
        check(
            "FTF-H027-P4C-B-SOURCE",
            f"declared on source: the trace source previews the real table "
            f"({[r.values for r in routed.rows]})",
            [tuple(r.values) for r in routed.rows] == [(1, "a"), (2, "b")],
        )
        for label, boundary in (
            ("nothing declared", _boundary()),
            ("declared only on data", _boundary(data=[endpoint])),
        ):
            with _ProcessBoundary(boundary):
                try:
                    trace.validate_and_preview_postgres_source(config)
                    refused: object = "previewed"
                except Exception as exc:  # noqa: BLE001 -- the outcome under test
                    refused = exc
            check(
                "FTF-H027-P4C-B-SOURCE",
                f"{label}: the trace source is refused before any connection ({refused!r})",
                type(refused) is trace.TraceSourceDestinationRefusedError,
            )
    finally:
        with psycopg.connect(conninfo, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA "{schema}" CASCADE')

    if FAILURES:
        print(f"FTF-H027-P4c-B database integration: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-B database integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
