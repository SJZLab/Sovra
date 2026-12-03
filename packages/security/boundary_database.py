"""FTF-H027-P4c-B -- the platform database connection inside the declared private boundary.

Every SQLAlchemy engine the product opens on its own Postgres database (the API, the
membership admin CLI, the upload sweeper and the training-worker bindings) is created by
`create_platform_engine`:

  * no private boundary configured: `sqlalchemy.create_engine(url)` itself, unchanged;
  * a boundary configured: before any connection, the URL must name exactly one TCP host
    and port declared on the boundary's `data` surface (FTF-0901 `data`), with no
    `hostaddr` of its own; the declared endpoint is resolved, every address must lie in its
    declared network, and the one validated address and the declared port are handed to the
    driver as `hostaddr` and `port`,
    so the driver dials exactly that address and never re-resolves the name. A refusal is
    `PlatformDatabaseNotPermittedError` (content-free, names the surface) and a refusal
    event, raised at start -- never a later connection failure, never retried.

A SQLite URL opens a local file, not a network connection, and is left unchanged.

The boundary module is imported only when it may apply (already loaded, or
`SOVRA_PRIVATE_BOUNDARY` present); once it may, the process's cached
`runtime_private_boundary()` decides alone, as for every other routed transport.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError

__all__ = [
    "DATA_SURFACE",
    "PlatformDatabaseNotPermittedError",
    "PlatformDatabaseUnreachableError",
    "create_platform_engine",
    "platform_database_connect_args",
]

DATA_SURFACE = "data"
_BOUNDARY_ENV_VAR = "SOVRA_PRIVATE_BOUNDARY"
_POSTGRES_DEFAULT_PORT = 5432


class PlatformDatabaseNotPermittedError(RuntimeError):
    """With the private boundary enforced, the platform database is not a declared `data`
    endpoint (or did not resolve inside its declared network). Content-free: it names the
    surface, never the URL, host, port, user or database."""

    code = "platform_database_not_permitted"

    def __init__(self) -> None:
        super().__init__(
            "platform database is not permitted by the private boundary: declare it on the "
            "boundary's data surface"
        )


class PlatformDatabaseUnreachableError(ConnectionError):
    """The declared platform database did not resolve: an outage, kept apart from a
    refusal. Content-free."""

    code = "platform_database_unreachable"

    def __init__(self) -> None:
        super().__init__("the declared platform database did not resolve")


def platform_database_connect_args(database_url: str) -> dict[str, Any]:
    """The driver arguments that pin the platform database inside the boundary: `{}` with
    no boundary (or a SQLite file), `{"hostaddr": <validated address>, "port": <declared
    port>}` with one. Raises `PlatformDatabaseNotPermittedError` before any connection when
    the boundary refuses."""
    if (
        "packages.security.privacy_boundary" not in sys.modules
        and _BOUNDARY_ENV_VAR not in os.environ
    ):
        return {}
    from packages.security.privacy_boundary import (
        BOUNDARY_REFUSALS,
        BoundaryTransportError,
        admit_tcp_destination,
        runtime_private_boundary,
    )

    boundary = runtime_private_boundary()
    if boundary is None:
        return {}
    try:
        url = make_url(database_url)
    except (ArgumentError, ValueError):
        # Unparseable -- a host list's comma-joined ports included: never one declared TCP
        # endpoint, so it is refused (coded, with its refusal event) like an undeclared one.
        url = None
    if url is not None and url.get_backend_name() == "sqlite":
        return {}
    host: object = None if url is None else url.host
    port: object = _POSTGRES_DEFAULT_PORT if url is None or url.port is None else url.port
    if (
        url is None
        or url.get_backend_name() != "postgresql"
        # Only psycopg (libpq) takes the pinned `hostaddr`; any other driver (asyncpg, a bare
        # `postgresql://` defaulting to psycopg2) would connect unpinned, so it is refused.
        or url.get_driver_name() != "psycopg"
        or "host" in url.query
        or "hostaddr" in url.query
        or "port" in url.query
        or "service" in url.query
        or not isinstance(host, str)
        or "," in host
    ):
        # Another backend, a host list, or an address, port or service of its own: never a
        # single declared TCP endpoint, so it is refused like an undeclared one.
        host = None
    try:
        pinned = admit_tcp_destination(boundary, DATA_SURFACE, host, port)
    except BoundaryTransportError:
        # The declared endpoint did not resolve: an outage, never a refusal (Law 17).
        raise PlatformDatabaseUnreachableError() from None
    except BOUNDARY_REFUSALS:
        raise PlatformDatabaseNotPermittedError() from None
    # Both pinned explicitly: libpq's own PGPORT / PGSERVICE defaults never apply.
    return {"hostaddr": pinned, "port": port}


def create_platform_engine(database_url: str, **kwargs: Any) -> Engine:
    """`sqlalchemy.create_engine(database_url, **kwargs)`, pinned inside the boundary."""
    pin = platform_database_connect_args(database_url)
    if pin:
        kwargs["connect_args"] = {**kwargs.get("connect_args", {}), **pin}
    return create_engine(database_url, **kwargs)
