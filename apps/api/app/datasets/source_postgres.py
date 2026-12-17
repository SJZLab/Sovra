"""PostgreSQL source connector (FTF-H012-P2; FINE_TUNING_FACTORY_RELEASE_1.md Section 8.1 step 1,
Section 65, Section 67.1 "PostgreSQL" row, Section 67.3).

Section 67.1: "Read-only connection, allowlisted schema/table/view and columns, filter UI, stable
key" -> "Generated parameterized SELECT, repeatable snapshot/export strategy, statement timeout and
backpressure; no user SQL or writes." This module turns one approved `database` grant into one
immutable JSONL extract, through the shared contract in `source_ingestion.py`:

- The grant is data, never SQL. Its schema, table, columns and stable key are validated
  identifiers embedded with `psycopg.sql.Identifier`; its filters are (allowlisted column, one of
  six fixed comparison operators, scalar value) triples whose values travel only as bound
  parameters.
  Every statement is generated here; nothing a caller wrote is ever executed.
- Read-only twice over: the session starts with `default_transaction_read_only=on` and every
  transaction is `READ ONLY`. Every statement runs under a `statement_timeout`.
- The snapshot is pinned when the ingestion starts, in one `REPEATABLE READ` transaction: the
  columns the grant names must be visible to the source role, the stable key must be of a type with
  a total order this module can page by, non-null and unique, and the server encoding must be
  UTF-8. The pin records the exact number of rows, the exact extract size and an order-independent
  content fingerprint (the sum of the first 60 bits of each row line's MD5, computed by the source
  itself).
- The extract is read in keyset pages (`WHERE key > $last ORDER BY key LIMIT n`), one page per
  chunk, so a resumed step re-reads exactly the page it stopped in and nothing else (backpressure:
  at most one page is held in memory). Each row is one line: the source's own `to_jsonb` text of the
  granted columns.
- Drift is refused, never mixed in (Section 67.1): before the extract becomes a Dataset version,
  the stored extract is checked line by line against the pin (row count, size and fingerprint). A
  row added, removed or changed while the extract was read breaks the match: `source_changed`.
- The connection goes only where the grant says and the deployment allows: the host is resolved
  and validated by FTF-H006 (a private address only inside an allowlisted network, never a cloud
  metadata address), and with a declared private boundary only to a `tcp` endpoint of its `source`
  surface whose network holds every resolved address. libpq is given the validated address
  (`hostaddr`), so it never resolves the name again (no DNS rebinding).

Errors are content-free `SourceIngestionError` codes: an outage, a timeout or a dropped connection
is transient (`blocked`, resumable); a refused login, a missing table or column, a grant that does
not parse, a duplicate or null key, an unsupported key type or encoding is a terminal verdict.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import socket
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
from packages.security.outbound_guard import OutboundGuardError, resolve_and_validate
from packages.security.privacy_boundary import PrivateBoundary, classify_destination
from packages.security.url_policy import (
    ConnectionPolicy,
    OutboundPolicyError,
    normalize_host_literal,
    validate_resolved_address,
)
from psycopg import sql

from app.datasets.source_ingestion import (
    MAX_EXTRACT_BYTES,
    ExtractChunk,
    SourceIngestionError,
    StepClock,
)

__all__ = [
    "PAGE_ROWS",
    "POSTGRES_SOURCE_TYPES",
    "ExtractVerifier",
    "PostgresSnapshot",
    "PostgresSourceConfig",
    "PostgresSourceGrant",
    "connect_source",
    "parse_postgres_source_grant",
    "postgres_extract_chunks",
    "postgres_snapshot_from_json",
    "resolve_source_address",
    "snapshot_postgres_source",
    "validate_postgres_source_config",
]

POSTGRES_SOURCE_TYPES = frozenset({"database"})
PAGE_ROWS = 1000
MAX_COLUMNS = 256
MAX_FILTERS = 16
STATEMENT_TIMEOUT_MS = 30_000
CAPTURE_TIMEOUT_MS = 300_000
CONNECT_TIMEOUT_SECONDS = 10
# FTF-H012-P3-F1: client-side bounds on the source connection, beside the server's own
# statement_timeout (which a hostile server need not keep). tcp_user_timeout ends a connection
# whose sent data goes unacknowledged for 30 s; the keepalives find a silent peer within
# 10 + 3 x 5 s. A server that keeps answering but slowly is bounded by `_SocketWatchdog`.
SOURCE_KEEPALIVES: Mapping[str, int] = {
    "tcp_user_timeout": 30_000,
    "keepalives": 1,
    "keepalives_idle": 10,
    "keepalives_interval": 5,
    "keepalives_count": 3,
}
CONTENT_TYPE = "application/jsonl"

_CONFIG_KEYS = frozenset(
    {"host", "port", "database", "schema", "table", "columns", "key_column", "filters", "sslmode"}
)
_CREDENTIAL_KEYS = frozenset({"username", "password"})
_FILTER_KEYS = frozenset({"column", "op", "value"})
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_DATABASE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}")
_USERNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,62}")
# Control-plane TLS ruling (2026-12-02): never plaintext; `verify-full` (the server is verified
# against the system trust store) anywhere, `require` (encrypted, not verified) only for an address
# inside a declared private network.
_SSLMODES = frozenset({"verify-full", "require"})
_OPERATORS = {"eq": "=", "ne": "<>", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
# The key types this module pages by, and how a key value is kept in the watermark.
_KEY_TYPES = {
    "smallint": "int",
    "integer": "int",
    "bigint": "int",
    "text": "text",
    "character varying": "text",
    "uuid": "uuid",
}
_SHA = re.compile(r"[0-9a-f]{64}")
_DIGITS = re.compile(r"0|[1-9][0-9]{0,40}")
# SQLSTATE classes: 08 connection, 53 resources, 57 operator intervention (cancel, shutdown).
_TRANSIENT_CLASSES = ("08", "53", "57")
_ACCESS_DENIED = frozenset({"28000", "28P01", "42501"})
_CONTRACT_UNKNOWN = frozenset({"42P01", "42703", "3F000", "3D000"})
# A refused login has no SQLSTATE in libpq: the server's own FATAL text is all there is. Only these
# (English, the server default) are terminal; any other connect failure stays transient.
_LOGIN_REFUSED = re.compile(
    "password authentication failed|no pg_hba.conf entry|does not exist|permission denied"
)
# libpq's root store for `verify-full` (the operating system's); the other modes take none.
_TLS = {"verify-full": {"sslrootcert": "system"}}
# How a key value is kept in the watermark, and how it is ordered (text: byte order, the same on
# every server whatever its default collation).
_WATERMARK_TYPES: dict[str, type] = {"int": int, "text": str, "uuid": str}
_ORDER_SUFFIX = {"int": "", "text": ' COLLATE "C"', "uuid": ""}
# A server certificate libpq could not verify (client-side text, so not localized by the server).
_TLS_REFUSED = re.compile("certificate verify failed|does not match host name")
_BAD_FILTER = frozenset({"22P02", "42883", "42804", "22003", "22007", "22008"})

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Connect = Callable[..., Any]


@dataclass(frozen=True)
class SourceFilter:
    column: str
    op: str
    value: str | int | bool


@dataclass(frozen=True)
class PostgresSourceConfig:
    """A connection's checked config: the grant without its credential (FTF-H012-P5-F1)."""

    host: str
    port: int
    database: str
    schema: str
    table: str
    columns: tuple[str, ...]
    key_column: str
    filters: tuple[SourceFilter, ...]
    sslmode: str
    verify_server: bool


@dataclass(frozen=True)
class PostgresSourceGrant:
    """One approved database grant, exactly as the secret manager holds it."""

    host: str
    port: int
    database: str
    schema: str
    table: str
    columns: tuple[str, ...]
    key_column: str
    filters: tuple[SourceFilter, ...]
    sslmode: str
    verify_server: bool
    username: str
    password: str

    def __repr__(self) -> str:  # never print the credential
        return f"PostgresSourceGrant({self.host}:{self.port}/{self.schema}.{self.table})"


def _identifier(value: object) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise SourceIngestionError("source_config_invalid")
    return value


def _filter(value: object, allowed: frozenset[str]) -> SourceFilter:
    if not isinstance(value, Mapping) or set(value) != _FILTER_KEYS:
        raise SourceIngestionError("source_config_invalid")
    column, op, scalar = value["column"], value["op"], value["value"]
    # The type first: an unhashable op (a list, an object) is refused, never a TypeError.
    if _identifier(column) not in allowed or not isinstance(op, str) or op not in _OPERATORS:
        raise SourceIngestionError("source_config_invalid")
    if type(scalar) not in (str, int, bool):
        raise SourceIngestionError("source_config_invalid")
    if isinstance(scalar, str) and ("\x00" in scalar or len(scalar) > 1024):
        raise SourceIngestionError("source_config_invalid")
    return SourceFilter(column, op, scalar)


def validate_postgres_source_config(config: object) -> PostgresSourceConfig:
    """`config` is the connection's stored config (exactly `host`, `port`, `database`, `schema`,
    `table`, `columns`, `key_column`, `filters`, `sslmode`). Anything else is
    `source_config_invalid`; no part of it is ever SQL. FTF-H012-P5-F1: the API checks a
    connection's config with this at create, before anything is stored; ingestion checks it again
    through `parse_postgres_source_grant`."""
    if not isinstance(config, Mapping) or set(config) != _CONFIG_KEYS:
        raise SourceIngestionError("source_config_invalid")
    host, port, database = config["host"], config["port"], config["database"]
    if not isinstance(host, str) or (
        _HOST.fullmatch(host) is None and normalize_host_literal(host) is None
    ):
        raise SourceIngestionError("source_config_invalid")
    if type(port) is not int or not 1 <= port <= 65535:
        raise SourceIngestionError("source_config_invalid")
    if not isinstance(database, str) or _DATABASE.fullmatch(database) is None:
        raise SourceIngestionError("source_config_invalid")
    if not isinstance(config["sslmode"], str) or config["sslmode"] not in _SSLMODES:
        raise SourceIngestionError("source_config_invalid")
    columns = config["columns"]
    if not isinstance(columns, list) or not 1 <= len(columns) <= MAX_COLUMNS:
        raise SourceIngestionError("source_config_invalid")
    names = tuple(_identifier(column) for column in columns)
    if len(set(names)) != len(names):
        raise SourceIngestionError("source_config_invalid")
    key = _identifier(config["key_column"])
    filters = config["filters"]
    if not isinstance(filters, list) or len(filters) > MAX_FILTERS:
        raise SourceIngestionError("source_config_invalid")
    allowed = frozenset(names) | {key}
    return PostgresSourceConfig(
        host=host,
        port=port,
        database=database,
        schema=_identifier(config["schema"]),
        table=_identifier(config["table"]),
        columns=names,
        key_column=key,
        filters=tuple(_filter(item, allowed) for item in filters),
        sslmode=config["sslmode"],
        verify_server=config["sslmode"] == "verify-full",
    )


def parse_postgres_source_grant(config: object, credential: object) -> PostgresSourceGrant:
    """`validate_postgres_source_config` and the connection's stored secret (a JSON object with
    exactly `username` and `password`). Anything else is `source_config_invalid`."""
    checked = validate_postgres_source_config(config)
    try:
        secret = json.loads(credential) if isinstance(credential, str) else None
    except ValueError:
        secret = None
    if not isinstance(secret, dict) or set(secret) != _CREDENTIAL_KEYS:
        raise SourceIngestionError("source_config_invalid")
    username, password = secret["username"], secret["password"]
    if not isinstance(username, str) or _USERNAME.fullmatch(username) is None:
        raise SourceIngestionError("source_config_invalid")
    if not isinstance(password, str) or not password or "\x00" in password:
        raise SourceIngestionError("source_config_invalid")
    return PostgresSourceGrant(
        host=checked.host,
        port=checked.port,
        database=checked.database,
        schema=checked.schema,
        table=checked.table,
        columns=checked.columns,
        key_column=checked.key_column,
        filters=checked.filters,
        sslmode=checked.sslmode,
        verify_server=checked.verify_server,
        username=username,
        password=password,
    )


def resolve_source_address(
    grant: PostgresSourceGrant,
    private_networks: tuple[Network, ...],
    boundary: PrivateBoundary | None,
) -> str:
    """The one address the connection may use. Without a boundary: FTF-H006 on every resolved
    address, a private one only inside `private_networks`. With a boundary: the grant must be a
    declared `tcp` endpoint of its `source` surface, and every resolved address in its network."""
    networks = private_networks
    if boundary is not None:
        found = classify_destination(boundary, "source", f"tcp://{grant.host}:{grant.port}")
        if found.endpoint is None:
            raise SourceIngestionError("source_outside_boundary")
        networks = (found.endpoint.network,)
    policy = ConnectionPolicy(
        name="dataset_source_ingestion",
        allowed_ports=frozenset({grant.port}),
        explicit_private_allowlist=networks,
    )
    try:
        literal = normalize_host_literal(grant.host)
        if literal is not None:
            validate_resolved_address(grant.host, literal, policy)
            addresses = [literal]
        else:
            addresses = [
                ipaddress.ip_address(ip)
                for _family, ip in resolve_and_validate(grant.host, grant.port, policy)
            ]
    except OutboundPolicyError:
        raise SourceIngestionError("source_refused_by_policy") from None
    except OutboundGuardError:
        raise SourceIngestionError("source_unavailable", transient=True) from None
    if boundary is not None and not all(address in networks[0] for address in addresses):
        raise SourceIngestionError("source_outside_boundary")
    if not grant.verify_server and not all(
        any(address in network for network in networks) for address in addresses
    ):
        # An unverified (`require`) connection only to a declared private network.
        raise SourceIngestionError("source_config_invalid")
    return str(addresses[0])


def _verdict(exc: psycopg.Error) -> SourceIngestionError:
    state = exc.sqlstate or ""
    if state in _ACCESS_DENIED:
        return SourceIngestionError("source_access_denied")
    if state in _CONTRACT_UNKNOWN:
        return SourceIngestionError("source_contract_unknown")
    if state in _BAD_FILTER:
        return SourceIngestionError("source_config_invalid")
    if not state or state[:2] in _TRANSIENT_CLASSES:
        return SourceIngestionError("source_unavailable", transient=True)
    return SourceIngestionError("source_query_failed")


class _SocketWatchdog:
    """FTF-H012-P3-F1: the step's time on one source connection. When it is spent the
    connection's socket is shut down -- through a duplicate of libpq's descriptor, from the
    timer's thread -- so a read blocked on a slow or silent server returns at once with an
    error, which the caller reports as `source_too_slow`. `shutdown` acts on the socket, not
    the descriptor, and only wakes the blocked `recv`; libpq then closes its own descriptor."""

    def __init__(self, clock: StepClock) -> None:
        self._clock = clock
        self._conn: Any = None
        self._lock = threading.Lock()
        self._done = False
        self.expired = False
        self._timer: threading.Timer | None = None

    def start(self, conn: Any) -> None:
        self._conn = conn
        self._timer = threading.Timer(max(self._clock.remaining(), 0.0), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.expired = True
        try:
            duplicate = os.dup(self._conn.pgconn.socket)
        except (OSError, psycopg.Error, AttributeError):
            return
        try:
            sock = socket.socket(fileno=duplicate)
        except OSError:
            os.close(duplicate)
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        finally:
            sock.close()

    def verdict(self, exc: psycopg.Error) -> SourceIngestionError:
        if self.expired:
            return SourceIngestionError("source_too_slow", transient=True)
        return _verdict(exc)

    def stop(self) -> None:
        with self._lock:
            self._done = True
        if self._timer is not None:
            self._timer.cancel()


def connect_source(
    grant: PostgresSourceGrant,
    address: str,
    *,
    timeout_ms: int,
    connect: Connect = psycopg.connect,
    watchdog: _SocketWatchdog | None = None,
) -> Any:
    """A read-only connection to exactly `address`, with every libpq parameter given explicitly
    (the password is never looked up in a password file). `watchdog` starts on the connection
    as soon as it exists, so the read-only check is bounded too."""
    tls = _TLS.get(grant.sslmode, {})
    try:
        conn = connect(
            host=grant.host,
            hostaddr=address,
            port=grant.port,
            dbname=grant.database,
            user=grant.username,
            password=grant.password,
            sslmode=grant.sslmode,
            **tls,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            **SOURCE_KEEPALIVES,
            application_name="sovra-dataset-source",
            client_encoding="UTF8",
            options=(
                f"-c default_transaction_read_only=on -c statement_timeout={timeout_ms} "
                "-c idle_in_transaction_session_timeout=60000"
            ),
            autocommit=False,
        )
    except psycopg.Error as exc:
        message = str(exc)
        if exc.sqlstate is None and _TLS_REFUSED.search(message) is not None:
            raise SourceIngestionError("source_tls_unverified") from None
        if exc.sqlstate is None and _LOGIN_REFUSED.search(message) is not None:
            raise SourceIngestionError("source_access_denied") from None
        raise _verdict(exc) from None
    if watchdog is not None:
        watchdog.start(conn)
    conn.read_only = True
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SHOW transaction_read_only")
            state = cur.fetchone()
    except psycopg.Error as exc:
        conn.close()
        raise (watchdog.verdict(exc) if watchdog is not None else _verdict(exc)) from None
    if state is None or state[0] != "on":
        # Defence in depth: the session must really be read-only before anything is read.
        conn.close()
        raise SourceIngestionError("source_not_read_only")
    return conn


def _relation(grant: PostgresSourceGrant) -> sql.Composed:
    return sql.SQL("{}.{}").format(sql.Identifier(grant.schema), sql.Identifier(grant.table))


def _ordered_key(grant: PostgresSourceGrant, key_type: str) -> sql.Composable:
    return sql.SQL("t.{}" + _ORDER_SUFFIX[key_type]).format(sql.Identifier(grant.key_column))


def _where(grant: PostgresSourceGrant, extra: sql.Composable | None) -> sql.Composable:
    clauses: list[sql.Composable] = [
        sql.SQL("t.{} {} %s").format(sql.Identifier(item.column), sql.SQL(_OPERATORS[item.op]))
        for item in grant.filters
    ]
    if extra is not None:
        clauses.append(extra)
    if not clauses:
        return sql.SQL("")
    return sql.SQL(" WHERE ") + sql.SQL(" AND ").join(clauses)


def _line(grant: PostgresSourceGrant) -> sql.Composed:
    columns = sql.SQL(", ").join(sql.SQL("t.{}").format(sql.Identifier(c)) for c in grant.columns)
    return sql.SQL("(SELECT to_jsonb(x) FROM (SELECT {}) x)::text").format(columns)


def _params(grant: PostgresSourceGrant) -> list[object]:
    return [item.value for item in grant.filters]


@dataclass(frozen=True)
class PostgresSnapshot:
    """What `snapshot_postgres_source` pinned. `document` is stored; its SHA-256 is the manifest
    digest the ingestion records."""

    key_type: str
    row_count: int
    extract_bytes: int
    fingerprint: str
    captured_at: str

    def to_json(self) -> dict[str, object]:
        return {
            "key_type": self.key_type,
            "row_count": self.row_count,
            "extract_bytes": self.extract_bytes,
            "fingerprint": self.fingerprint,
            "content_type": CONTENT_TYPE,
        }

    @property
    def manifest_sha256(self) -> str:
        return _digest(self.to_json())


def _digest(document: object) -> str:
    return hashlib.sha256(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def postgres_snapshot_from_json(
    document: object, sha256: str, captured_at: str
) -> PostgresSnapshot:
    """Reloads a stored pin; a document that is not exactly what was stored is
    `snapshot_invalid`."""
    if (
        not isinstance(document, dict)
        or set(document)
        != {"key_type", "row_count", "extract_bytes", "fingerprint", "content_type"}
        or document["key_type"] not in ("int", "text", "uuid")
        or type(document["row_count"]) is not int
        or document["row_count"] < 1
        or type(document["extract_bytes"]) is not int
        or document["extract_bytes"] < 1
        or not isinstance(document["fingerprint"], str)
        or _DIGITS.fullmatch(document["fingerprint"]) is None
        or not isinstance(sha256, str)
        or _SHA.fullmatch(sha256) is None
        or not hmac.compare_digest(_digest(document), sha256)
    ):
        raise SourceIngestionError("snapshot_invalid")
    snapshot = PostgresSnapshot(
        key_type=document["key_type"],
        row_count=document["row_count"],
        extract_bytes=document["extract_bytes"],
        fingerprint=document["fingerprint"],
        captured_at=captured_at,
    )
    if snapshot.to_json() != document:  # e.g. another content type
        raise SourceIngestionError("snapshot_invalid")
    return snapshot


def snapshot_postgres_source(
    grant: PostgresSourceGrant,
    address: str,
    *,
    connect: Connect = psycopg.connect,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    step: StepClock | None = None,
) -> PostgresSnapshot:
    """Pins what the grant names, in one REPEATABLE READ transaction, within the step's time."""
    watchdog = _SocketWatchdog(step if step is not None else StepClock())
    try:
        conn = connect_source(
            grant, address, timeout_ms=CAPTURE_TIMEOUT_MS, connect=connect, watchdog=watchdog
        )
    except BaseException:
        watchdog.stop()
        raise
    try:
        with conn.transaction(), conn.cursor() as cur:
            # A role that could write to the granted relation is not a read-only grant.
            cur.execute(
                "SELECT has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE') "
                "OR has_any_column_privilege(c.oid, 'INSERT, UPDATE') "
                "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                "ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s",
                (grant.schema, grant.table),
            )
            writable = cur.fetchone()
            if writable is not None and writable[0]:
                raise SourceIngestionError("source_role_can_write")
            cur.execute("SHOW server_encoding")
            if cur.fetchone()[0] != "UTF8":
                raise SourceIngestionError("source_encoding_unsupported")
            cur.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s",
                (grant.schema, grant.table),
            )
            visible = {name: kind for name, kind in cur.fetchall()}
            if any(column not in visible for column in (*grant.columns, grant.key_column)):
                raise SourceIngestionError("source_contract_unknown")
            key_type = _KEY_TYPES.get(visible[grant.key_column])
            if key_type is None:
                raise SourceIngestionError("unsupported_key_type")
            query = sql.SQL(
                "SELECT count(*), count(q.k), count(DISTINCT q.k), "
                "coalesce(sum(octet_length(q.line) + 1), 0), "
                "coalesce(sum(('x' || substr(md5(q.line), 1, 15))::bit(60)::bigint::numeric), 0)"
                "::text FROM (SELECT {key} AS k, {line} AS line FROM {rel} t{where}) q"
            ).format(
                key=_ordered_key(grant, key_type),
                line=_line(grant),
                rel=_relation(grant),
                where=_where(grant, None),
            )
            cur.execute(query, _params(grant))
            rows, keyed, distinct, size, fingerprint = cur.fetchone()
    except psycopg.Error as exc:
        raise watchdog.verdict(exc) from None
    finally:
        watchdog.stop()
        conn.close()
    if rows == 0:
        raise SourceIngestionError("source_empty")
    if size > MAX_EXTRACT_BYTES:
        # Refused before anything is uploaded (Section 67.3's 10 GiB source limit).
        raise SourceIngestionError("source_too_large")
    if keyed != rows:
        raise SourceIngestionError("null_stable_key")
    if distinct != rows:
        raise SourceIngestionError("non_unique_stable_key")
    return PostgresSnapshot(
        key_type=key_type,
        row_count=int(rows),
        extract_bytes=int(size),
        fingerprint=str(fingerprint),
        captured_at=clock().isoformat(),
    )


def _key_value(value: object, key_type: str) -> object:
    """A key as the watermark keeps it (JSON-safe)."""
    return _WATERMARK_TYPES[key_type](value)


def postgres_extract_chunks(
    grant: PostgresSourceGrant,
    snapshot: PostgresSnapshot,
    address: str,
    position: object,
    *,
    connect: Connect = psycopg.connect,
    page_rows: int = PAGE_ROWS,
    step: StepClock | None = None,
) -> Iterator[ExtractChunk]:
    """The extract from the row after key `position` (None: from the first row), one keyset page
    per chunk. Each chunk's position is the key it starts after, so a chunk can be re-read
    exactly."""
    if position is not None and type(position) is not _WATERMARK_TYPES[snapshot.key_type]:
        raise SourceIngestionError("watermark_invalid")
    key = _ordered_key(grant, snapshot.key_type)
    after = sql.SQL("{} > %s").format(key)
    clock = step if step is not None else StepClock()
    watchdog = _SocketWatchdog(clock)
    try:
        conn = connect_source(
            grant, address, timeout_ms=STATEMENT_TIMEOUT_MS, connect=connect, watchdog=watchdog
        )
    except BaseException:
        watchdog.stop()
        raise
    try:
        last: object = position
        while True:
            # Between pages; a page blocked mid-read is the watchdog's.
            clock.require()
            query = sql.SQL(
                "SELECT t.{k}, {line} FROM {rel} t{where} ORDER BY {key} LIMIT %s"
            ).format(
                k=sql.Identifier(grant.key_column),
                line=_line(grant),
                rel=_relation(grant),
                where=_where(grant, after if last is not None else None),
                key=key,
            )
            params = [*_params(grant), *([last] if last is not None else []), page_rows]
            try:
                with conn.transaction(), conn.cursor() as cur:
                    cur.execute(query, params)
                    page = cur.fetchall()
            except psycopg.Error as exc:
                raise watchdog.verdict(exc) from None
            if not page:
                return
            data = b"".join(line.encode("utf-8") + b"\n" for _key, line in page)
            yield ExtractChunk(data, last)
            last = _key_value(page[-1][0], snapshot.key_type)
            if len(page) < page_rows:
                return
    finally:
        watchdog.stop()
        conn.close()


class ExtractVerifier:
    """Checks a stored extract against the pin, streaming: the same number of lines, the same
    size and the same fingerprint the source computed when the ingestion started."""

    def __init__(self, snapshot: PostgresSnapshot) -> None:
        self._snapshot = snapshot
        self._tail = b""
        self._lines = 0
        self._sum = 0
        self._size = 0

    def update(self, data: bytes) -> None:
        self._size += len(data)
        buffer = self._tail + data
        *lines, self._tail = buffer.split(b"\n")
        for line in lines:
            self._lines += 1
            self._sum += int(hashlib.md5(line, usedforsecurity=False).hexdigest()[:15], 16)

    def finish(self) -> None:
        if (
            self._tail
            or self._lines != self._snapshot.row_count
            or self._size != self._snapshot.extract_bytes
            or self._sum != int(self._snapshot.fingerprint)
        ):
            raise SourceIngestionError("source_changed")
