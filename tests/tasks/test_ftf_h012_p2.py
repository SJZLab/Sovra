#!/usr/bin/env python3
# ruff: noqa: E501
# mypy: disable-error-code="union-attr,arg-type,return-value,func-returns-value,misc,attr-defined"
"""FTF-H012-P2 negative-test proof -- the PostgreSQL source connector on the shared ingestion
contract (FINE_TUNING_FACTORY_RELEASE_1.md Section 67.1 "PostgreSQL" row), without services.

`tests/integration/test_ftf_h012_p2_postgres_ingestion.py` proves the same against a real seeded
PostgreSQL 16. Here a fake PostgreSQL interprets the statements the connector generates (so every
statement, parameter and connection setting is observable and every failure can be injected), and
the runner is the real service on the FTF-H012-P1 SQLite harness.

G  the grant is exact: every config/credential key, identifier, filter, port, host and sslmode
   rule, and the credential never prints
A  the connection address: FTF-H006 on literals and names (private only when allowlisted, cloud
   metadata never), the private boundary's `source` surface (tcp endpoint, its network)
Q  every statement is generated: identifiers quoted, values only as parameters, text keys in byte
   order, filters on granted columns only
C  libpq parameters are explicit and pinned (hostaddr, read-only session, statement timeout,
   sslrootcert only for verify-full); each SQLSTATE class has its verdict
P  the pin: encoding, visible columns, key type, null/duplicate keys, empty, the stored document
E  the extract: keyset pages, positions, resume from any watermark, a bad watermark, the verifier
V  the runner end to end: completed with the exact bytes, drift refused, an outage resumed, every
   refusal stores nothing, the database connector is exact-matched
Run: python3 tests/tasks/test_ftf_h012_p2.py
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import ipaddress
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import psycopg  # noqa: E402
import yaml  # noqa: E402
from packages.security import privacy_boundary as pb  # noqa: E402
from psycopg import sql  # noqa: E402

from app.datasets import dataset_source_ingestion_service as service  # noqa: E402
from app.datasets import source_postgres as pg  # noqa: E402
from app.datasets.source_ingestion import ExtractProgress, advance_extract  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "h012p1", Path(__file__).with_name("test_ftf_h012_p1.py")
)
assert _spec is not None and _spec.loader is not None
h1 = importlib.util.module_from_spec(_spec)
sys.modules["h012p1"] = h1
_spec.loader.exec_module(h1)

FAILURES: list[str] = []
MIB = 1024**2
CONFIG: dict[str, Any] = {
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
CREDENTIAL = json.dumps({"username": "reader", "password": "pw-SECRET-77"})
NETS = (ipaddress.ip_network("10.20.0.0/16"),)


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [FTF-H012-P2 {criterion}] {description}")


def code_of(fn: Any) -> str | None:
    return h1.code_of(fn)


def grant(**changes: Any) -> pg.PostgresSourceGrant:
    return pg.parse_postgres_source_grant({**CONFIG, **changes}, CREDENTIAL)


# ------------------------------------------------------------------------------------------------
# The fake PostgreSQL
# ------------------------------------------------------------------------------------------------


def jsonb_text(row: dict[str, Any]) -> str:
    """PostgreSQL's own jsonb text form: keys by (byte length, bytes), ", " and ": "."""
    keys = sorted(row, key=lambda k: (len(k.encode()), k.encode()))
    return (
        "{"
        + ", ".join(f"{json.dumps(k)}: {json.dumps(row[k], ensure_ascii=False)}" for k in keys)
        + "}"
    )


def line_hash(line: str) -> int:
    return int(hashlib.md5(line.encode(), usedforsecurity=False).hexdigest()[:15], 16)


_OPS = {
    "=": lambda a, b: a == b,
    "<>": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}
_CLAUSE = re.compile(r't\."(\w+)"(?: COLLATE "C")? (=|<>|<=|>=|<|>) %s')


class FakeCursor:
    def __init__(self, db: FakePG) -> None:
        self.db = db
        self.result: list[tuple[Any, ...]] = []

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, query: Any, params: Any = ()) -> None:
        text = query if isinstance(query, str) else query.as_string(None)
        params = list(params or ())
        self.db.statements.append((text, params))
        self.db.tick(text)
        if text == "SHOW transaction_read_only":
            self.result = [(self.db.read_only_state,)]
        elif "has_table_privilege" in text:
            self.result = [(self.db.can_write,)] if params == ["app", "tickets"] else []
        elif text == "SHOW server_encoding":
            self.result = [(self.db.encoding,)]
        elif "information_schema.columns" in text:
            self.result = list(self.db.columns.items()) if params == ["app", "tickets"] else []
        elif text.startswith("SELECT count(*)"):
            rows = self._rows(text, params)
            lines = [self._line(text, row) for row in rows]
            keys = [row.get(self.db.key) for row in rows]
            self.result = [
                (
                    len(rows),
                    sum(1 for k in keys if k is not None),
                    len({k for k in keys if k is not None}),
                    sum(len(line.encode()) + 1 for line in lines),
                    str(sum(line_hash(line) for line in lines)),
                )
            ]
        elif text.startswith("SELECT t."):
            limit = params[-1]
            rows = sorted(self._rows(text, params[:-1]), key=lambda r: r[self.db.key])[:limit]
            self.result = [(row[self.db.key], self._line(text, row)) for row in rows]
        else:
            raise AssertionError(f"unexpected statement {text}")

    def _rows(self, text: str, params: list[Any]) -> list[dict[str, Any]]:
        clauses = _CLAUSE.findall(text.split(" FROM ", 1)[1] if " FROM " in text else text)
        clauses = [c for c in clauses]
        assert len(clauses) == len(params), (clauses, params)
        return [
            row
            for row in self.db.rows
            if all(
                _OPS[op](row[col], value) for (col, op), value in zip(clauses, params, strict=True)
            )
        ]

    def _line(self, text: str, row: dict[str, Any]) -> str:
        names = re.search(r"\(SELECT to_jsonb\(x\) FROM \(SELECT (.*?)\) x\)", text).group(1)
        columns = re.findall(r't\."(\w+)"', names)
        return jsonb_text({c: row[c] for c in columns})

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.result[0] if self.result else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self.result)


class FakeConn:
    def __init__(self, db: FakePG) -> None:
        self.db = db
        self.read_only: bool | None = None
        self.isolation_level: Any = None
        self.closed = False

    def transaction(self) -> Any:
        conn = self

        class _Tx:
            def __enter__(self) -> None:
                conn.db.transactions.append((conn.read_only, conn.isolation_level))

            def __exit__(self, *exc: Any) -> None:
                return None

        return _Tx()

    def cursor(self) -> FakeCursor:
        return FakeCursor(self.db)

    def close(self) -> None:
        self.closed = True


class FakePG:
    def __init__(self, rows: int = 25) -> None:
        self.encoding = "UTF8"
        self.read_only_state = "on"
        self.can_write = False
        self.columns = {"id": "bigint", "subject": "text", "team": "text", "body": "text"}
        self.key = "id"
        self.rows = [
            {"id": i, "subject": f"s é {i}", "team": "a" if i % 2 else "b", "body": "x" * (i % 5)}
            for i in range(1, rows + 1)
        ]
        self.connects: list[dict[str, Any]] = []
        self.conns: list[FakeConn] = []
        self.statements: list[tuple[str, list[Any]]] = []
        self.transactions: list[tuple[Any, Any]] = []
        self.connect_error: BaseException | None = None
        # Raise `error` on the n-th statement matching `needle`.
        self.fail_on: tuple[str, int, BaseException] | None = None
        self._seen: dict[str, int] = {}

    def tick(self, text: str) -> None:
        if self.fail_on is None:
            return
        needle, nth, error = self.fail_on
        if needle in text:
            self._seen[needle] = self._seen.get(needle, 0) + 1
            if self._seen[needle] == nth:
                self.fail_on = None
                raise error

    def connect(self, **kwargs: Any) -> FakeConn:
        self.connects.append(kwargs)
        if self.connect_error is not None:
            raise self.connect_error
        conn = FakeConn(self)
        self.conns.append(conn)
        return conn

    def expected(self, team: str = "a") -> bytes:
        rows = sorted((r for r in self.rows if r["team"] == team), key=lambda r: r["id"])
        return b"".join(
            jsonb_text({c: r[c] for c in ("id", "subject", "team")}).encode() + b"\n" for r in rows
        )


def sqlstate(code: str) -> psycopg.Error:
    return psycopg.errors.lookup(code)("x")


# ------------------------------------------------------------------------------------------------
# G: the grant
# ------------------------------------------------------------------------------------------------


def part_g() -> None:
    good = grant()
    check(
        "G-OK",
        "a complete grant parses",
        (
            good.host,
            good.port,
            good.database,
            good.schema,
            good.table,
            good.columns,
            good.key_column,
        )
        == ("10.20.0.5", 5432, "crm", "app", "tickets", ("id", "subject", "team"), "id")
        and good.filters == (pg.SourceFilter("team", "eq", "a"),)
        and (good.sslmode, good.username, good.password)
        == ("verify-full", "reader", "pw-SECRET-77"),
    )
    check(
        "G-REPR",
        "the grant never prints its credential",
        "pw-SECRET" not in repr(good) and "reader" not in repr(good),
    )
    bad_configs: dict[str, Any] = {
        "not a mapping": ["x"],
        "a missing key": {k: v for k, v in CONFIG.items() if k != "filters"},
        "an extra key": {**CONFIG, "query": "SELECT 1"},
        "host blank": {**CONFIG, "host": ""},
        "host with a path": {**CONFIG, "host": "db/x"},
        "host with a space": {**CONFIG, "host": "db x"},
        "host a number": {**CONFIG, "host": 5},
        "port 0": {**CONFIG, "port": 0},
        "port 65536": {**CONFIG, "port": 65536},
        "port a string": {**CONFIG, "port": "5432"},
        "port a bool": {**CONFIG, "port": True},
        "database blank": {**CONFIG, "database": ""},
        "database with a space": {**CONFIG, "database": "a b"},
        "database a number": {**CONFIG, "database": 3},
        "schema injected": {**CONFIG, "schema": 'app"; DROP TABLE x; --'},
        "table injected": {**CONFIG, "table": "t; DELETE FROM t"},
        "table quoted": {**CONFIG, "table": '"t"'},
        "table 64 chars": {**CONFIG, "table": "t" * 64},
        "a column injected": {**CONFIG, "filters": [], "columns": ["id", "subject); DROP"]},
        "a column a number": {**CONFIG, "filters": [], "columns": ["id", 5]},
        "no columns": {**CONFIG, "filters": [], "columns": []},
        "columns a string": {**CONFIG, "filters": [], "columns": "id"},
        "257 columns": {**CONFIG, "filters": [], "columns": [f"c{i}" for i in range(257)]},
        "a duplicate column": {**CONFIG, "filters": [], "columns": ["id", "id"]},
        "key injected": {**CONFIG, "key_column": "id DESC"},
        "filters a dict": {**CONFIG, "filters": {"column": "team"}},
        "17 filters": {**CONFIG, "filters": [CONFIG["filters"][0]] * 17},
        "a filter on an ungranted column": {
            **CONFIG,
            "filters": [{"column": "body", "op": "eq", "value": "a"}],
        },
        "a filter with an unknown op": {
            **CONFIG,
            "filters": [{"column": "team", "op": "like", "value": "a"}],
        },
        "a filter with raw sql as op": {
            **CONFIG,
            "filters": [{"column": "team", "op": "= 'a' OR 1=1 --", "value": "a"}],
        },
        "a filter value a list": {
            **CONFIG,
            "filters": [{"column": "team", "op": "eq", "value": ["a"]}],
        },
        "a filter value null": {
            **CONFIG,
            "filters": [{"column": "team", "op": "eq", "value": None}],
        },
        "a filter value a float": {
            **CONFIG,
            "filters": [{"column": "team", "op": "eq", "value": 1.5}],
        },
        "a filter value with NUL": {
            **CONFIG,
            "filters": [{"column": "team", "op": "eq", "value": "a\x00"}],
        },
        "a filter value over 1024 chars": {
            **CONFIG,
            "filters": [{"column": "team", "op": "eq", "value": "a" * 1025}],
        },
        "a filter with an extra key": {
            **CONFIG,
            "filters": [{"column": "team", "op": "eq", "value": "a", "raw": "1=1"}],
        },
        "a filter not a mapping": {**CONFIG, "filters": ["team = 'a'"]},
        "an upper-case op": {
            **CONFIG,
            "filters": [{"column": "team", "op": "EQ", "value": "a"}],
        },
        "an op with a space": {
            **CONFIG,
            "filters": [{"column": "team", "op": " eq", "value": "a"}],
        },
        "sslmode prefer": {**CONFIG, "sslmode": "prefer"},
        "sslmode disable (never plaintext)": {**CONFIG, "sslmode": "disable"},
        "sslmode verify-ca (no declared CA reference)": {**CONFIG, "sslmode": "verify-ca"},
        "sslmode upper": {**CONFIG, "sslmode": "REQUIRE"},
    }
    for label, config in bad_configs.items():
        check(
            "G-CONFIG",
            f"{label}: source_config_invalid",
            code_of(lambda config=config: pg.parse_postgres_source_grant(config, CREDENTIAL))
            == "source_config_invalid",
        )
    for label, credential in {
        "not JSON": "user:pw",
        "not a string": {"username": "u", "password": "p"},
        "a list": "[]",
        "a missing password": json.dumps({"username": "u"}),
        "an extra key": json.dumps({"username": "u", "password": "p", "host": "h"}),
        "a blank password": json.dumps({"username": "u", "password": ""}),
        "a password with NUL": json.dumps({"username": "u", "password": "p\x00"}),
        "a password a number": json.dumps({"username": "u", "password": 5}),
        "a username with a space": json.dumps({"username": "a b", "password": "p"}),
        "a username a number": json.dumps({"username": 5, "password": "p"}),
    }.items():
        check(
            "G-CREDENTIAL",
            f"a credential {label}: source_config_invalid",
            code_of(
                lambda credential=credential: pg.parse_postgres_source_grant(CONFIG, credential)
            )
            == "source_config_invalid",
        )
    for label, changes in {
        "a hostname": {"host": "db.internal.example"},
        "an IPv6 literal": {"host": "fd00::5"},
        "port 1": {"port": 1},
        "port 65535": {"port": 65535},
        "no filters": {"filters": []},
        "a single column": {"columns": ["id"], "filters": []},
        "16 filters": {"filters": [CONFIG["filters"][0]] * 16},
        "256 columns": {
            "columns": [f"c{i}" for i in range(256)],
            "key_column": "c0",
            "filters": [],
        },
        "a filter on the key": {"filters": [{"column": "id", "op": "ge", "value": 3}]},
        "a bool filter": {"filters": [{"column": "team", "op": "ne", "value": True}]},
        "a 1024-char filter value": {
            "filters": [{"column": "team", "op": "eq", "value": "a" * 1024}]
        },
        "sslmode require": {"sslmode": "require"},
        "a 63-char table": {"table": "t" * 63},
        "a key outside the columns": {"key_column": "rowid"},
    }.items():
        check("G-OK", f"{label} parses", code_of(lambda changes=changes: grant(**changes)) is None)
    check(
        "G-FILTER",
        "every operator maps to exactly one SQL comparison",
        pg._OPERATORS == {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="},
    )


# ------------------------------------------------------------------------------------------------
# A: where the connection may go
# ------------------------------------------------------------------------------------------------


def boundary_with(source: list[dict[str, Any]]) -> pb.PrivateBoundary:
    doc = yaml.safe_load((ROOT / "infra" / "policies" / "private_data_plane.yaml").read_text())
    doc = copy.deepcopy(doc)
    doc["surfaces"]["source"] = source
    return pb.parse_private_boundary(doc)


def part_a() -> None:
    g = grant()
    check(
        "A-ALLOW",
        "an allowlisted private literal is used as is",
        pg.resolve_source_address(g, NETS, None) == "10.20.0.5",
    )
    check(
        "A-PRIVATE",
        "a private literal outside the allowlist is source_refused_by_policy",
        code_of(lambda: pg.resolve_source_address(g, (), None)) == "source_refused_by_policy",
    )
    check(
        "A-PRIVATE",
        "loopback is refused without an allowlist",
        code_of(lambda: pg.resolve_source_address(grant(host="127.0.0.1"), (), None))
        == "source_refused_by_policy",
    )
    check(
        "A-METADATA",
        "a cloud metadata address is refused even when allowlisted",
        code_of(
            lambda: pg.resolve_source_address(
                grant(host="169.254.169.254"), (ipaddress.ip_network("169.254.0.0/16"),), None
            )
        )
        == "source_refused_by_policy",
    )
    check(
        "A-ENCODED",
        "an encoded loopback literal is refused like loopback",
        code_of(lambda: pg.resolve_source_address(grant(host="2130706433"), (), None))
        == "source_refused_by_policy",
    )
    check(
        "A-NAME",
        "a name resolving to loopback is checked on the resolved address",
        code_of(lambda: pg.resolve_source_address(grant(host="localhost"), (), None))
        == "source_refused_by_policy"
        and pg.resolve_source_address(
            grant(host="localhost"),
            (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")),
            None,
        )
        in ("127.0.0.1", "::1"),
    )
    check(
        "A-DNS",
        "a name that does not resolve is a transient source_unavailable",
        code_of(lambda: pg.resolve_source_address(grant(host="no-such-host.invalid"), (), None))
        == "source_unavailable~",
    )
    declared = boundary_with(
        [
            {
                "name": "crm",
                "scheme": "tcp",
                "host": "10.20.0.5",
                "port": 5432,
                "network": "10.20.0.5/32",
            }
        ]
    )
    check(
        "A-BOUNDARY",
        "a declared tcp source endpoint is the address (the deployment allowlist is not used)",
        pg.resolve_source_address(g, (), declared) == "10.20.0.5",
    )
    for label, changes in {
        "another host": {"host": "10.20.0.6"},
        "another port": {"port": 5433},
    }.items():
        check(
            "A-BOUNDARY",
            f"{label} than the declared endpoint is source_outside_boundary",
            code_of(
                lambda changes=changes: pg.resolve_source_address(grant(**changes), NETS, declared)
            )
            == "source_outside_boundary",
        )
    http_only = boundary_with(
        [
            {
                "name": "crm",
                "scheme": "http",
                "host": "10.20.0.5",
                "port": 5432,
                "network": "10.20.0.5/32",
            }
        ]
    )
    check(
        "A-BOUNDARY",
        "an http endpoint at the same host and port is not a database endpoint",
        code_of(lambda: pg.resolve_source_address(g, NETS, http_only)) == "source_outside_boundary",
    )
    check(
        "A-BOUNDARY",
        "a boundary with no source surface refuses",
        code_of(lambda: pg.resolve_source_address(g, NETS, boundary_with([])))
        == "source_outside_boundary",
    )
    named = boundary_with(
        [
            {
                "name": "crm",
                "scheme": "tcp",
                "host": "localhost",
                "port": 5432,
                "network": "10.9.9.0/24",
            }
        ]
    )
    check(
        "A-BOUNDARY",
        "a declared name that resolves outside its declared network is refused",
        code_of(lambda: pg.resolve_source_address(grant(host="localhost"), NETS, named))
        in ("source_outside_boundary", "source_refused_by_policy"),
    )
    # A declared name whose DNS answer is a public address outside the declared network: H006
    # alone would allow a public address, the boundary's own network check must refuse it.
    crm = boundary_with(
        [
            {
                "name": "crm",
                "scheme": "tcp",
                "host": "crm.internal",
                "port": 5432,
                "network": "10.20.0.0/24",
            }
        ]
    )
    saved = pg.resolve_and_validate
    try:
        for answer, want in (
            ([(2, "93.184.216.34")], "source_outside_boundary"),
            ([(2, "10.20.0.7"), (2, "93.184.216.34")], "source_outside_boundary"),
            ([(2, "10.20.0.7")], None),
        ):
            pg.resolve_and_validate = lambda host, port, policy, answer=answer: answer
            got = code_of(lambda: pg.resolve_source_address(grant(host="crm.internal"), (), crm))
            check(
                "A-BOUNDARY", f"a declared name answering {answer}: {want} (got {got})", got == want
            )
        check(
            "A-BOUNDARY",
            "inside the network, the first answer is the address",
            pg.resolve_source_address(grant(host="crm.internal"), (), crm) == "10.20.0.7",
        )
    finally:
        pg.resolve_and_validate = saved


# ------------------------------------------------------------------------------------------------
# Q, C, P: statements, connection, the pin
# ------------------------------------------------------------------------------------------------


def part_q() -> None:
    db = FakePG()
    g = grant(
        filters=[
            {"column": "team", "op": "eq", "value": "a' OR '1'='1"},
            {"column": "id", "op": "ge", "value": 2},
        ]
    )
    check(
        "Q-PARAM",
        "an injection attempt in a filter value matches nothing (source_empty), it is not SQL",
        code_of(lambda: pg.snapshot_postgres_source(g, "10.20.0.5", connect=db.connect))
        == "source_empty",
    )
    capture, params = db.statements[-1]
    check(
        "Q-PARAM",
        f"filter values travel only as parameters ({params})",
        params == ["a' OR '1'='1", 2] and "OR '1'='1" not in capture,
    )
    check(
        "Q-IDENT",
        "every identifier is quoted",
        'FROM "app"."tickets" t' in capture
        and 't."team" = %s' in capture
        and 't."id" >= %s' in capture
        and '(SELECT to_jsonb(x) FROM (SELECT t."id", t."subject", t."team") x)::text' in capture,
    )
    check(
        "Q-FINGERPRINT",
        "the pin counts rows, keys, distinct keys, bytes and the 60-bit MD5 sum",
        "count(*), count(q.k), count(DISTINCT q.k)" in capture
        and "sum(octet_length(q.line) + 1)" in capture
        and "('x' || substr(md5(q.line), 1, 15))::bit(60)::bigint::numeric" in capture,
    )
    check(
        "Q-READ",
        "only SELECT and SHOW statements are ever issued",
        all(text.startswith(("SELECT", "SHOW")) for text, _ in db.statements),
    )
    db = FakePG()
    db.columns["id"] = "text"
    for row in db.rows:
        row["id"] = f"k{row['id']:03d}"
    tg = grant(filters=[])
    snap = pg.snapshot_postgres_source(tg, "10.20.0.5", connect=db.connect)
    check("Q-TEXT", "a text key pins as text", snap.key_type == "text")
    list(
        pg.postgres_extract_chunks(tg, snap, "10.20.0.5", "k005", connect=db.connect, page_rows=10)
    )
    page, page_params = db.statements[-1]
    check(
        "Q-TEXT",
        "a text key is compared and ordered in byte order",
        't."id" COLLATE "C" > %s' in page and 'ORDER BY t."id" COLLATE "C" LIMIT %s' in page,
    )
    check("Q-PAGE", "the page bound is a parameter", page_params[-1] == 10)
    plain = FakePG()
    pg.snapshot_postgres_source(grant(filters=[]), "10.20.0.5", connect=plain.connect)
    check(
        "Q-WHERE",
        "no filter and no lower bound: no WHERE clause at all",
        " WHERE " not in plain.statements[-1][0] and plain.statements[-1][1] == [],
    )
    check(
        "Q-COUNT",
        "the pin's key is collated like the pages",
        'SELECT t."id" COLLATE "C" AS k' in db.statements[-3][0]
        or 't."id" COLLATE "C" AS k' in "".join(t for t, _ in db.statements),
    )


def part_c() -> None:
    db = FakePG()
    pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect)
    kwargs = db.connects[-1]
    check(
        "C-PARAMS",
        f"libpq gets the pinned address and explicit parameters ({sorted(kwargs)})",
        kwargs["host"] == "10.20.0.5"
        and kwargs["hostaddr"] == "10.20.0.5"
        and (kwargs["port"], kwargs["dbname"], kwargs["user"], kwargs["password"])
        == (5432, "crm", "reader", "pw-SECRET-77")
        and kwargs["sslmode"] == "verify-full"
        and kwargs["sslrootcert"] == "system"
        and kwargs["connect_timeout"] == pg.CONNECT_TIMEOUT_SECONDS
        and kwargs["client_encoding"] == "UTF8"
        and kwargs["autocommit"] is False,
    )
    check(
        "C-READONLY",
        "the session is read-only with a capture statement timeout",
        "-c default_transaction_read_only=on" in kwargs["options"]
        and f"-c statement_timeout={pg.CAPTURE_TIMEOUT_MS}" in kwargs["options"],
    )
    check(
        "C-TX",
        "every transaction is READ ONLY and REPEATABLE READ",
        db.transactions
        and all(t == (True, psycopg.IsolationLevel.REPEATABLE_READ) for t in db.transactions),
    )
    check("C-CLOSE", "the capture connection is closed", db.conns[-1].closed)
    for mode in ("require",):
        db = FakePG()
        pg.snapshot_postgres_source(grant(sslmode=mode), "10.20.0.5", connect=db.connect)
        check(
            "C-TLS",
            f"sslmode {mode} is passed through without a root store",
            db.connects[-1]["sslmode"] == mode and "sslrootcert" not in db.connects[-1],
        )
    db = FakePG()
    snap = pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect)
    list(pg.postgres_extract_chunks(grant(), snap, "10.20.0.5", None, connect=db.connect))
    check(
        "C-TIMEOUT",
        "extract pages run under the page statement timeout",
        f"-c statement_timeout={pg.STATEMENT_TIMEOUT_MS}" in db.connects[-1]["options"]
        and (pg.STATEMENT_TIMEOUT_MS, pg.CAPTURE_TIMEOUT_MS) == (30_000, 300_000),
    )
    check("C-CLOSE", "the extract connection is closed when exhausted", db.conns[-1].closed)
    db = FakePG()
    stream = pg.postgres_extract_chunks(
        grant(), snap, "10.20.0.5", None, connect=db.connect, page_rows=2
    )
    next(stream)
    stream.close()
    check("C-CLOSE", "a stream stopped early closes its connection", db.conns[-1].closed)

    verdicts = {
        "28000": "source_access_denied",
        "28P01": "source_access_denied",
        "42501": "source_access_denied",
        "42P01": "source_contract_unknown",
        "42703": "source_contract_unknown",
        "3F000": "source_contract_unknown",
        "3D000": "source_contract_unknown",
        "22P02": "source_config_invalid",
        "42883": "source_config_invalid",
        "42804": "source_config_invalid",
        "22003": "source_config_invalid",
        "22007": "source_config_invalid",
        "22008": "source_config_invalid",
        "57014": "source_unavailable~",
        "57P01": "source_unavailable~",
        "53300": "source_unavailable~",
        "08006": "source_unavailable~",
        "25006": "source_query_failed",
        "XX000": "source_query_failed",
        "42601": "source_query_failed",
    }
    for state, want in verdicts.items():
        db = FakePG()
        db.fail_on = ("count(*)", 1, sqlstate(state))
        got = code_of(
            lambda db=db: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect)
        )
        check("C-VERDICT", f"SQLSTATE {state} is {want} (got {got})", got == want)
        check("C-CLOSE", f"the connection is closed after {state}", db.conns[-1].closed)
    for message, want in {
        'FATAL:  password authentication failed for user "reader"': "source_access_denied",
        "FATAL:  no pg_hba.conf entry for host": "source_access_denied",
        'FATAL:  database "crm" does not exist': "source_access_denied",
        "FATAL:  permission denied for database crm": "source_access_denied",
        "Connection refused": "source_unavailable~",
        "FATAL:  sorry, too many clients already": "source_unavailable~",
        "timeout expired": "source_unavailable~",
        "SSL error: certificate verify failed": "source_tls_unverified",
        'server certificate for "db" does not match host name "crm"': "source_tls_unverified",
    }.items():
        db = FakePG()
        db.connect_error = psycopg.OperationalError(f"connection failed: {message}")
        got = code_of(
            lambda db=db: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect)
        )
        check("C-LOGIN", f"a connect failure '{message[:40]}' is {want} (got {got})", got == want)
    db = FakePG()
    db.connect_error = sqlstate("53300")
    check(
        "C-LOGIN",
        "a connect failure with a SQLSTATE uses its class even if the text matches",
        code_of(lambda: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect))
        == "source_unavailable~",
    )


def part_r() -> None:
    """The control-plane TLS ruling and the read-only defences."""
    public = "93.184.216.34"
    for mode, host, nets, want in (
        ("verify-full", public, (), None),
        ("require", public, (), "source_config_invalid"),
        ("require", "10.20.0.5", NETS, None),
        ("verify-full", "10.20.0.5", NETS, None),
    ):
        got = code_of(
            lambda mode=mode, host=host, nets=nets: pg.resolve_source_address(
                grant(sslmode=mode, host=host), nets, None
            )
        )
        check(
            "R-TLS",
            f"sslmode {mode} to {host} with allowlist {nets}: {want} (got {got})",
            got == want,
        )
    saved = pg.resolve_and_validate
    try:
        # A name answering one private and one public address: `require` needs every address
        # inside a declared private network; verify-full does not.
        pg.resolve_and_validate = lambda hostname, port, policy: [(2, "10.20.0.5"), (2, public)]
        for mode, want in (("require", "source_config_invalid"), ("verify-full", None)):
            got = code_of(
                lambda mode=mode: pg.resolve_source_address(
                    grant(sslmode=mode, host="crm.example"), NETS, None
                )
            )
            check(
                "R-TLS",
                f"{mode} to a name answering private+public: {want} (got {got})",
                got == want,
            )
    finally:
        pg.resolve_and_validate = saved
    inside = boundary_with(
        [
            {
                "name": "crm",
                "scheme": "tcp",
                "host": "10.20.0.5",
                "port": 5432,
                "network": "10.20.0.5/32",
            }
        ]
    )
    check(
        "R-TLS",
        "require to a declared boundary endpoint is inside a declared private network",
        code_of(lambda: pg.resolve_source_address(grant(sslmode="require"), (), inside)) is None,
    )
    check(
        "R-TLS",
        "verify-full and require are the only accepted modes; verify-full flags verification",
        pg._SSLMODES == frozenset({"verify-full", "require"})
        and grant().verify_server is True
        and grant(sslmode="require").verify_server is False,
    )
    for state in ("off", "", "ON"):
        db = FakePG()
        db.read_only_state = state
        got = code_of(
            lambda db=db: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect)
        )
        check(
            "R-READONLY",
            f"transaction_read_only {state!r} after connecting is source_not_read_only (got {got})",
            got == "source_not_read_only" and db.conns[-1].closed,
        )
    db = FakePG()
    db.fail_on = ("SHOW transaction_read_only", 1, sqlstate("08006"))
    got = code_of(lambda: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect))
    check(
        "R-READONLY",
        f"a connection lost while reading the read-only state is typed and closed (got {got})",
        got == "source_unavailable~" and db.conns[-1].closed,
    )
    db = FakePG()
    pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect)
    check(
        "R-READONLY",
        "the read-only state is read right after connecting, before anything else",
        db.statements[0][0] == "SHOW transaction_read_only",
    )
    db = FakePG()
    db.can_write = True
    check(
        "R-WRITE",
        "a role that can write to the granted relation is source_role_can_write",
        code_of(lambda: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect))
        == "source_role_can_write"
        and db.conns[-1].closed,
    )
    check(
        "R-WRITE",
        "the privilege check names the granted schema and table as parameters",
        any(
            "has_table_privilege" in t
            and "has_any_column_privilege" in t
            and ps == ["app", "tickets"]
            for t, ps in db.statements
        ),
    )


def part_p() -> None:
    db = FakePG()
    snap = pg.snapshot_postgres_source(
        grant(), "10.20.0.5", connect=db.connect, clock=lambda: h1.NOW
    )
    expected = db.expected()
    lines = expected.split(b"\n")[:-1]
    check(
        "P-PIN",
        "the pin is the filtered rows, the exact extract size and the MD5 sum",
        (snap.key_type, snap.row_count, snap.extract_bytes, snap.fingerprint)
        == ("int", 13, len(expected), str(sum(line_hash(line.decode()) for line in lines)))
        and snap.captured_at == h1.NOW.isoformat(),
    )
    check(
        "P-DOC",
        "the stored document reloads with its digest",
        pg.postgres_snapshot_from_json(snap.to_json(), snap.manifest_sha256, "t")
        == pg.PostgresSnapshot(
            snap.key_type, snap.row_count, snap.extract_bytes, snap.fingerprint, "t"
        ),
    )
    doc = snap.to_json()
    tampered = {
        "a fingerprint with a sign": {**doc, "fingerprint": "-1"},
        "a fingerprint with leading zero": {**doc, "fingerprint": "01"},
        "a fingerprint a number": {**doc, "fingerprint": 1},
        "zero rows": {**doc, "row_count": 0},
        "rows a bool": {**doc, "row_count": True},
        "zero bytes": {**doc, "extract_bytes": 0},
        "bytes a string": {**doc, "extract_bytes": "5"},
        "an unknown key type": {**doc, "key_type": "numeric"},
        "another content type": {**doc, "content_type": "text/csv"},
        "an extra key": {**doc, "x": 1},
        "a missing key": {k: v for k, v in doc.items() if k != "row_count"},
        "not a dict": [doc],
    }
    for label, value in tampered.items():
        check(
            "P-DOC",
            f"{label} (digest recomputed): snapshot_invalid",
            code_of(
                lambda value=value: pg.postgres_snapshot_from_json(value, pg._digest(value), "t")
            )
            == "snapshot_invalid",
        )
    for label, digest in {
        "another digest": "0" * 64,
        "an upper-case digest": snap.manifest_sha256.upper(),
        "a short digest": snap.manifest_sha256[:63],
        "no digest": None,
    }.items():
        check(
            "P-DOC",
            f"{label}: snapshot_invalid",
            code_of(lambda digest=digest: pg.postgres_snapshot_from_json(doc, digest, "t"))
            == "snapshot_invalid",
        )

    def pinned(prepare: Any, **changes: Any) -> str | None:
        db = FakePG()
        prepare(db)
        return code_of(
            lambda: pg.snapshot_postgres_source(grant(**changes), "10.20.0.5", connect=db.connect)
        )

    check(
        "P-ENC",
        "a non-UTF-8 server is source_encoding_unsupported",
        pinned(lambda db: setattr(db, "encoding", "LATIN1")) == "source_encoding_unsupported",
    )
    check(
        "P-ENC",
        "the encoding is matched exactly",
        pinned(lambda db: setattr(db, "encoding", "utf8")) == "source_encoding_unsupported",
    )
    check(
        "P-COLUMNS",
        "a table with no visible columns is source_contract_unknown",
        pinned(lambda db: db.columns.clear()) == "source_contract_unknown",
    )
    check(
        "P-COLUMNS",
        "a granted column the role cannot see is source_contract_unknown",
        pinned(lambda db: db.columns.pop("subject")) == "source_contract_unknown",
    )
    check(
        "P-COLUMNS",
        "a key the role cannot see is source_contract_unknown",
        pinned(lambda db: None, key_column="rowid") == "source_contract_unknown",
    )
    check(
        "P-COLUMNS",
        "another table is source_contract_unknown",
        pinned(lambda db: None, table="other") == "source_contract_unknown",
    )
    check(
        "P-COLUMNS",
        "column names are matched exactly ('Subject' is not 'subject')",
        pinned(lambda db: None, columns=["id", "Subject", "team"]) == "source_contract_unknown",
    )
    for kind, want in {
        "smallint": "int",
        "integer": "int",
        "bigint": "int",
        "text": "text",
        "character varying": "text",
        "uuid": "uuid",
    }.items():
        db = FakePG()
        db.columns["id"] = kind
        check(
            "P-KEY",
            f"a {kind} key pins as {want}",
            pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=db.connect).key_type == want,
        )
    for kind in (
        "numeric",
        "timestamp with time zone",
        "double precision",
        "jsonb",
        "Bigint",
        "boolean",
    ):
        check(
            "P-KEY",
            f"a {kind} key is unsupported_key_type",
            pinned(lambda db, kind=kind: db.columns.__setitem__("id", kind))
            == "unsupported_key_type",
        )
    check(
        "P-EMPTY",
        "no row passes the filters: source_empty",
        pinned(lambda db: None, filters=[{"column": "team", "op": "eq", "value": "z"}])
        == "source_empty",
    )

    def null_key(db: FakePG) -> None:
        db.rows[0]["id"] = None

    def dup_key(db: FakePG) -> None:
        db.rows[2]["id"] = db.rows[0]["id"]

    check(
        "P-NULL",
        "a null stable key is null_stable_key",
        pinned(null_key, filters=[]) == "null_stable_key",
    )
    check(
        "P-DUP",
        "a duplicate stable key is non_unique_stable_key",
        pinned(dup_key, filters=[]) == "non_unique_stable_key",
    )
    one = FakePG(rows=1)
    single = pg.snapshot_postgres_source(grant(filters=[]), "10.20.0.5", connect=one.connect)
    check("P-ONE", "a single row is a valid pin", single.row_count == 1)
    size_db = FakePG()
    exact = len(size_db.expected())
    saved_limit = pg.MAX_EXTRACT_BYTES
    try:
        pg.MAX_EXTRACT_BYTES = exact
        at_limit = code_of(
            lambda: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=size_db.connect)
        )
        pg.MAX_EXTRACT_BYTES = exact - 1
        over = code_of(
            lambda: pg.snapshot_postgres_source(grant(), "10.20.0.5", connect=size_db.connect)
        )
    finally:
        pg.MAX_EXTRACT_BYTES = saved_limit
    check(
        "P-SIZE",
        f"an extract of exactly the limit pins; one byte over is source_too_large before any upload ({at_limit}, {over})",
        at_limit is None and over == "source_too_large" and pg.MAX_EXTRACT_BYTES == 10 * 1024**3,
    )
    tiny = {**single.to_json(), "row_count": 1, "extract_bytes": 1}
    check(
        "P-ONE",
        "a stored pin of one row and one byte reloads",
        code_of(lambda: pg.postgres_snapshot_from_json(tiny, pg._digest(tiny), "t")) is None,
    )


# ------------------------------------------------------------------------------------------------
# E: the extract
# ------------------------------------------------------------------------------------------------


def read_all(
    g: pg.PostgresSourceGrant, snap: pg.PostgresSnapshot, db: FakePG, page: int, max_parts: int = 1
) -> tuple[bytes, list[Any]]:
    parts: list[bytes] = []
    commits: list[Any] = []
    progress = ExtractProgress(position=None)
    while not progress.done:
        progress = advance_extract(
            lambda p: pg.postgres_extract_chunks(
                g, snap, "10.20.0.5", p, connect=db.connect, page_rows=page
            ),
            progress,
            part_bytes=5 * MIB,
            max_parts=max_parts,
            upload_part=lambda n, d: parts.append(d) or f"e{n}",
            commit=lambda p: commits.append(p.to_json()),
        )
    return b"".join(parts), commits


def part_e() -> None:
    db = FakePG(rows=40)
    g = grant()
    snap = pg.snapshot_postgres_source(g, "10.20.0.5", connect=db.connect)
    chunks = list(
        pg.postgres_extract_chunks(g, snap, "10.20.0.5", None, connect=db.connect, page_rows=6)
    )
    check(
        "E-PAGES",
        "one chunk per keyset page, each starting after the previous page's last key",
        [c.position for c in chunks] == [None, 11, 23, 35]
        and b"".join(c.data for c in chunks) == db.expected(),
    )
    check(
        "E-PAGES",
        "a short page ends the stream without another query",
        sum(1 for t, _ in db.statements if t.startswith("SELECT t.")) == 4,
    )
    db2 = FakePG(rows=24)
    s2 = pg.snapshot_postgres_source(g, "10.20.0.5", connect=db2.connect)
    chunks = list(
        pg.postgres_extract_chunks(g, s2, "10.20.0.5", None, connect=db2.connect, page_rows=6)
    )
    check(
        "E-PAGES",
        "an exactly full last page is followed by one empty probe (no empty chunk)",
        [c.position for c in chunks] == [None, 11]
        and all(c.data for c in chunks)
        and sum(1 for t, _ in db2.statements if t.startswith("SELECT t.")) == 3,
    )
    resumed = list(
        pg.postgres_extract_chunks(g, snap, "10.20.0.5", 23, connect=db.connect, page_rows=6)
    )
    check(
        "E-RESUME",
        "reading from a position re-yields exactly the rows after that key",
        b"".join(c.data for c in resumed)
        == b"".join(
            line + b"\n" for line in db.expected().split(b"\n")[:-1] if json.loads(line)["id"] > 23
        ),
    )
    data, commits = read_all(g, snap, db, 6)
    check("E-ALL", "the extract is exactly the filtered rows in key order", data == db.expected())
    big = FakePG(rows=1)
    big.rows = [{"id": i, "subject": "y" * 900, "team": "a", "body": ""} for i in range(1, 15001)]
    bsnap = pg.snapshot_postgres_source(g, "10.20.0.5", connect=big.connect)
    whole, commits = read_all(g, bsnap, big, 1000)
    check("E-MULTI", "a multi-part extract is exact", whole == big.expected() and len(commits) >= 3)
    for watermark in commits[:-1]:
        progress = ExtractProgress.from_json(watermark)
        start = sum(size for _n, size, _e in watermark["parts"])
        tail: list[bytes] = []
        while not progress.done:
            progress = advance_extract(
                lambda p: pg.postgres_extract_chunks(g, bsnap, "10.20.0.5", p, connect=big.connect),
                progress,
                part_bytes=5 * MIB,
                max_parts=1,
                upload_part=lambda n, d, tail=tail: tail.append(d) or f"e{n}",
                commit=lambda p: None,
            )
        check(
            "E-RESUME",
            f"resuming from the watermark after {len(watermark['parts'])} part(s) yields exactly the rest",
            b"".join(tail) == whole[start:],
        )
    for label, position in {
        "a string for an int key": "5",
        "a float": 5.0,
        "a list": [5],
        "a bool": True,
    }.items():
        check(
            "E-WATERMARK",
            f"{label}: watermark_invalid",
            code_of(
                lambda position=position: next(
                    pg.postgres_extract_chunks(g, snap, "10.20.0.5", position, connect=db.connect)
                )
            )
            == "watermark_invalid",
        )
    text_snap = pg.PostgresSnapshot("text", 1, 1, "1", "t")
    check(
        "E-WATERMARK",
        "an int position for a text key: watermark_invalid",
        code_of(
            lambda: next(
                pg.postgres_extract_chunks(g, text_snap, "10.20.0.5", 5, connect=db.connect)
            )
        )
        == "watermark_invalid",
    )
    db.fail_on = ("SELECT t.", 2, sqlstate("08006"))
    stream = pg.postgres_extract_chunks(g, snap, "10.20.0.5", None, connect=db.connect, page_rows=6)
    got = code_of(lambda: list(stream))
    check(
        "E-OUTAGE",
        "a lost connection mid-extract is transient source_unavailable",
        got == "source_unavailable~",
    )

    def verdict(data: bytes, s: pg.PostgresSnapshot = snap) -> str | None:
        v = pg.ExtractVerifier(s)

        def run() -> None:
            for i in range(0, len(data), 7):
                v.update(data[i : i + 7])
            v.finish()

        return code_of(run)

    good = db.expected()
    check("E-VERIFY", "the exact extract verifies (fed in 7-byte pieces)", verdict(good) is None)
    lines = good.split(b"\n")[:-1]
    swapped = lines[1].replace(b'"s', b'"S', 1)
    for label, data in {
        "a row missing": b"".join(line + b"\n" for line in lines[1:]),
        "a row duplicated": good + lines[0] + b"\n",
        "a row changed": b"".join(line + b"\n" for line in [lines[0], swapped, *lines[2:]]),
        "no final newline": good[:-1],
        "an extra empty line": good + b"\n",
        "a byte added inside a row": good.replace(b"}", b" }", 1),
        "nothing": b"",
    }.items():
        check("E-VERIFY", f"{label}: source_changed", verdict(data) == "source_changed")
    reordered = b"".join(line + b"\n" for line in [lines[1], lines[0], *lines[2:]])
    check(
        "E-VERIFY",
        "a reordered extract has the same multiset fingerprint (order is the page query's job)",
        verdict(reordered) is None,
    )


# ------------------------------------------------------------------------------------------------
# V: the runner end to end on the P1 harness
# ------------------------------------------------------------------------------------------------


def part_v() -> None:
    with h1.sqlite_world() as w:
        db = FakePG(rows=1)
        db.rows = [
            {
                "id": i,
                "subject": f"subject {i} " + "z" * 700,
                "team": "a" if i % 3 else "b",
                "body": "",
            }
            for i in range(1, 24001)
        ]
        runtime = w.runtime(connect=db.connect, private_networks=NETS)

        def connect_db(
            config: dict[str, Any] | None = None,
            credential: str = CREDENTIAL,
            source_type: str = "database",
        ) -> Any:
            cid = w.connect(source_type, config=config or CONFIG)
            w.secrets[w.connections[cid].credential_secret_ref] = credential
            return cid

        cid = connect_db()
        view, created = w.start(cid, "k-db", runtime=runtime)
        check(
            "V-START",
            "a database connection pins a snapshot",
            created
            and view["source_type"] == "database"
            and view["status"] == "capturing"
            and view["snapshot_object_count"] == 16000
            and view["snapshot_source_bytes"] == len(db.expected()),
        )
        row = w.rows()[-1]
        check(
            "V-START",
            "the stored snapshot is the pin and the watermark starts before the first key",
            row.snapshot_json["row_count"] == 16000
            and row.watermark_json["position"] is None
            and row.extract_content_type == "application/jsonl",
        )
        check(
            "V-SECRET",
            "no credential, host or table is stored on the row or shown",
            "pw-SECRET" not in json.dumps(row.snapshot_json)
            and "10.20.0.5" not in json.dumps(view)
            and "tickets" not in json.dumps(view),
        )
        views = w.run_to_end(cid, view["id"], runtime=runtime)
        final = views[-1]
        check(
            "V-RUN",
            f"1-part steps complete the ingestion ({[v['status'] for v in views]})",
            final["status"] == "completed" and len(views) >= 3 and final["dataset_id"],
        )
        stored = next(iter(w.storage.objects.values()))
        check(
            "V-BYTES",
            "the dataset is exactly the filtered rows in key order",
            stored == db.expected(),
        )
        check(
            "V-BYTES",
            "the recorded SHA-256 is of those bytes",
            final["content_sha256"] == hashlib.sha256(db.expected()).hexdigest(),
        )
        check(
            "V-READONLY",
            "every source statement was a SELECT or SHOW, in a read-only transaction",
            all(t.startswith(("SELECT", "SHOW")) for t, _ in db.statements)
            and all(ro is True for ro, _ in db.transactions),
        )

        # Drift: a row changes between two steps.
        cid = connect_db()
        view, _ = w.start(cid, "k-drift", runtime=runtime)
        first = w.run(cid, view["id"], runtime=runtime)
        db.rows[-2]["subject"] = "changed after the pin"
        views = w.run_to_end(cid, view["id"], runtime=runtime)
        check(
            "V-DRIFT",
            f"a row changed while reading fails the ingestion as source_changed ({views[-1]['status']}, {views[-1]['failure_code']})",
            first["status"] == "capturing"
            and (views[-1]["status"], views[-1]["failure_code"]) == ("failed", "source_changed"),
        )
        check(
            "V-DRIFT",
            "and no dataset is created",
            views[-1]["dataset_id"] is None,
        )
        db.rows[-2]["subject"] = "subject 23999 " + "z" * 700

        for label, mutate in {
            "a row added": lambda: db.rows.append(
                {"id": 30000, "subject": "new", "team": "a", "body": ""}
            ),
            "a row deleted": lambda: db.rows.pop(-3),
        }.items():
            cid = connect_db()
            view, _ = w.start(cid, "k-" + label.replace(" ", "-"), runtime=runtime)
            w.run(cid, view["id"], runtime=runtime)
            snapshot_rows = [dict(r) for r in db.rows]
            mutate()
            views = w.run_to_end(cid, view["id"], runtime=runtime)
            check(
                "V-DRIFT",
                f"{label} after the pin: source_changed",
                (views[-1]["status"], views[-1]["failure_code"]) == ("failed", "source_changed"),
            )
            db.rows = snapshot_rows

        # An outage mid-extract leaves the ingestion blocked; the next step resumes exactly.
        cid = connect_db()
        view, _ = w.start(cid, "k-outage", runtime=runtime)
        w.run(cid, view["id"], runtime=runtime)
        db.fail_on = ("SELECT t.", 3, psycopg.OperationalError("server closed the connection"))
        blocked = w.run(cid, view["id"], runtime=runtime)
        check(
            "V-OUTAGE",
            f"an outage blocks the step ({blocked['status']}, {blocked['last_error']})",
            (blocked["status"], blocked["last_error"]) == ("blocked", "source_unavailable"),
        )
        views = w.run_to_end(cid, view["id"], runtime=runtime)
        done = [o for k, o in w.storage.objects.items()]
        check(
            "V-RESUME",
            "the next steps complete with exactly the source bytes (no omission, no duplication)",
            views[-1]["status"] == "completed"
            and views[-1]["content_sha256"] == hashlib.sha256(db.expected()).hexdigest()
            and db.expected() in done,
        )

        # Refusals at start store nothing.
        before = len(w.rows())
        statements = len(db.statements)
        refusals = {
            "a bad config": (dict(CONFIG, query="SELECT 1"), CREDENTIAL, "source_config_invalid"),
            "a bad credential": (CONFIG, "user:pw", "source_config_invalid"),
            "an unallowlisted private address": (
                dict(CONFIG, host="10.99.0.1"),
                CREDENTIAL,
                "source_refused_by_policy",
            ),
        }
        for label, (config, credential, want) in refusals.items():
            cid = connect_db(config, credential)
            check(
                "V-REFUSE",
                f"{label}: {want}",
                code_of(lambda cid=cid: w.start(cid, "k-ref", runtime=runtime)) == want,
            )
        check(
            "V-REFUSE",
            "a refused grant never reached the database",
            len(db.statements) == statements,
        )
        cid = connect_db()
        check(
            "V-ENC",
            "a database extract is UTF-8 only (encoding_not_allowed)",
            code_of(lambda: w.start(cid, "k-enc", encoding="utf-16-le", runtime=runtime))
            == "encoding_not_allowed",
        )
        check(
            "V-ENC",
            "the encoding is matched exactly ('UTF-8' is not 'utf-8')",
            code_of(lambda: w.start(cid, "k-enc2", encoding="UTF-8", runtime=runtime))
            == "encoding_not_allowed",
        )
        db.connect_error = psycopg.OperationalError(
            'connection failed: FATAL:  password authentication failed for user "reader"'
        )
        check(
            "V-DENIED",
            "a refused login is source_access_denied",
            code_of(lambda: w.start(cid, "k-deny", runtime=runtime)) == "source_access_denied",
        )
        db.connect_error = psycopg.OperationalError("connection failed: Connection refused")
        check(
            "V-DOWN",
            "an unreachable database is a transient source_unavailable",
            code_of(lambda: w.start(cid, "k-down", runtime=runtime)) == "source_unavailable~",
        )
        db.connect_error = None
        check("V-REFUSE", "and nothing was stored for any refusal", len(w.rows()) == before)

        # A revoked secret or an unsupported key is a verdict on the next step.
        cid = connect_db()
        view, _ = w.start(cid, "k-revoke", runtime=runtime)
        w.connections[cid].connection_status = "revoked"
        revoked = w.run(cid, view["id"], runtime=runtime)
        check(
            "V-REVOKE",
            "a revoked grant fails the next step as source_revoked",
            (revoked["status"], revoked["failure_code"]) == ("failed", "source_revoked"),
        )
        cid = connect_db()
        view, _ = w.start(cid, "k-grant", runtime=runtime)
        w.secrets[w.connections[cid].connection_config_encrypted_ref] = json.dumps(
            dict(CONFIG, table="x;")
        )
        bad = w.run(cid, view["id"], runtime=runtime)
        check(
            "V-GRANT",
            "a grant that no longer parses fails the step as source_config_invalid",
            (bad["status"], bad["failure_code"]) == ("failed", "source_config_invalid"),
        )
        for variant in ("Database", "database ", "DATABASE", "postgres"):
            cid = connect_db(source_type=variant)
            check(
                "V-TYPE",
                f"source type {variant!r} is not the database connector (connector_not_available)",
                code_of(lambda cid=cid: w.start(cid, "k-var", runtime=runtime))
                == "connector_not_available",
            )
        for source_type in ("ftp", "mysql"):
            cid = connect_db(source_type=source_type)
            check(
                "V-TYPE",
                f"an unknown {source_type} connection is connector_not_available",
                code_of(lambda cid=cid: w.start(cid, "k-p3", runtime=runtime))
                == "connector_not_available",
            )
        check(
            "V-TYPE",
            "only `database` is the PostgreSQL connector",
            pg.POSTGRES_SOURCE_TYPES == frozenset({"database"}),
        )


def part_z() -> None:
    """Wiring: the runtime connects through psycopg by default; the module's own limits."""
    check(
        "Z-CONNECT",
        "the runtime's default connect is psycopg.connect",
        service.IngestionRuntime.__dataclass_fields__["connect"].default is psycopg.connect,
    )
    check(
        "Z-LIMITS",
        "pages of 1000 rows, 256 columns, 16 filters, 10 s connect timeout",
        (pg.PAGE_ROWS, pg.MAX_COLUMNS, pg.MAX_FILTERS, pg.CONNECT_TIMEOUT_SECONDS)
        == (1000, 256, 16, 10),
    )
    check(
        "Z-SQL",
        "statements are built with psycopg.sql",
        isinstance(pg._relation(grant()), sql.Composed),
    )


def main() -> None:
    h1._bound_runaways()
    part_g()
    part_a()
    part_q()
    part_c()
    part_r()
    part_p()
    part_e()
    part_v()
    part_z()
    if FAILURES:
        for failure in FAILURES:
            print(failure)
        print(f"FTF-H012-P2 task proof: {len(FAILURES)} check(s) failed")
        sys.exit(1)
    print("FTF-H012-P2 task proof: all checks passed")


if __name__ == "__main__":
    main()
