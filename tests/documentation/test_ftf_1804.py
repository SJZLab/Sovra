#!/usr/bin/env python3
# ruff: noqa: E501 -- the fault table keeps one fault per line
"""
FTF-1804 -- Data-flow diagrams.

`docs/operations/data_flow_diagrams.md` is the versioned source / browser / control / data /
history / model / telemetry data-flow map of the Factory. This test is its Definition of Done:
the map is DERIVED from the code and CHECKED against it, never typed in and trusted.

What is derived from the repository (never from the page):
  * the boundary surfaces (`packages.security.privacy_boundary.BOUNDARY_SURFACES`, their FTF-0901
    effect surface and whether the boundary refuses a raw body on them) and the endpoints the
    committed manifest `infra/policies/private_data_plane.yaml` declares on each, with its
    profile and digest -- the deployed profile the map is written for;
  * the route groups: every `include_router(build_*_router(...))` in `apps/api/app/main.py`
    and the module each builder comes from; on the clean run also the real app is built and
    every mounted route's endpoint module must belong to a mapped group;
  * the process entry points: every `__main__.py` and every module with a `__main__` guard under
    `apps/api/app` and `workers`, with the sub-commands its argparse parser declares;
  * the outbound call sites: every top-level definition in `apps/api/app`, `workers` and
    `packages` that references an outbound transport (the FTF-H006 guard, the private-boundary
    entry points, the LiteLLM gateway transport, `urllib.request.urlopen`,
    `socket.create_connection`, `sqlalchemy.create_engine`), resolved through its imports so a
    same-named local function is never counted; for each, the route it takes (computed from the
    transports it uses), the boundary surface it names where the code spells one, and whether
    any entry point reaches it through imports (`live`) or none does (`library-only`);
  * the cluster clients (modules that name the `kubectl` binary) and the Temporal clients
    (modules that import `temporalio`);
  * (FTF-1804-F2) every name the code uses from a network-capable library (NETWORK_LIBRARIES):
    each must be a transport above, or be excluded with the reason it opens nothing (a closed
    list for asyncio and SQLAlchemy, name by name for the rest, some scoped to one module); an
    unknown name, or an exclusion no use needs, is RED (M15). The transports include
    `psycopg.connect`, name resolution, the SQLAlchemy engine factories and asyncio's
    connections, and a transport counts when it is only referenced (a default argument);
  * the trust boundaries (the TB table of `docs/operations/security_architecture.md`).

What the page must then say, exactly: the same surfaces, endpoints, groups, entry points,
call sites, routes, surfaces and wiring; every flow named by a group, entry point or call site
exists and is drawn exactly once as a labelled edge in a Mermaid diagram (and no diagram edge is
undocumented); every flow names its trust boundary and what crosses it (content, a reference only,
identity only, a secret only, a health check only, or content-free telemetry only); all seven
categories have a flow.

The strict-privacy statement is COMPUTED (`strict_privacy_blockers`), never asserted: the page's
verdict and blocker list must equal the computed ones. A blocker is: a profile that is not
`zero_egress` / `air_gapped`; a map written for another manifest; a declared endpoint the map does
not document (or the reverse); an outbound call site the map does not document; a call site whose
route does not go through the boundary (FTF-H006 guard only, or a raw socket); a configured route
setting (gateway, identity provider, object store, database) whose URL is not a declared endpoint
of its surface; a documented flow that carries content out of the deployment (TB5); or a manifest
that does not load. So an undocumented content path, or an external judge / provider route in
the configuration, turns the statement RED (negative acceptance), and on a configuration where
every call site is bounded the same function returns no blocker (shown both ways below).

The rows the code decides (route groups, entry points, call sites, cluster and Temporal clients,
the strict-privacy statement) form one generated block on the page (FTF-1804-F3), written by
`--write` one row per line in a sorted order, so two changes adding rows do not collide; the test
regenerates it and compares (M16). Only a row's hand fields are kept from the page, and a new
row's are UNSET until a person fills them in.

Run directly: python3 tests/documentation/test_ftf_1804.py
Rewrite the generated block: python3 tests/documentation/test_ftf_1804.py --write
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (ROOT, ROOT / "apps/api"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from packages.security import privacy_boundary as pb  # noqa: E402
from packages.security.zero_egress_qualification_report import _ABSOLUTE  # noqa: E402

DOC = ROOT / "docs/operations/data_flow_diagrams.md"
MANIFEST = ROOT / "infra/policies/private_data_plane.yaml"
SECURITY_DOC = ROOT / "docs/operations/security_architecture.md"
MAIN = "apps/api/app/main.py"
# Every source directory the derivation reads. The CI gate step for this file is chosen from the
# repository paths it names (scripts/ci_gate_step.py), so each one is named here and
# check_inputs_named() fails when a production directory is missing from the list.
SOURCE_DIRS = (
    "apps/api/app",
    "packages/component_contracts",
    "packages/contracts",
    "packages/integrations",
    "packages/litellm_client",
    "packages/model_catalog",
    "packages/security",
    "packages/shared",
    "packages/storage",
    "workers/data",
    "workers/deploy",
    "workers/evaluation",
    "workers/training",
)
SOURCE_FILES = ("packages/__init__.py", "workers/__init__.py")
SCAN_ROOTS = ("apps/api/app", "packages", "workers")

# Each outbound transport and the module it must be imported from to count.
TRANSPORT_SOURCES: Mapping[str, str] = {
    "guarded_fetch": "packages.security.outbound_guard",
    "guarded_stream_fetch": "packages.security.outbound_guard",
    "boundary_fetch": "packages.security.privacy_boundary",
    "open_boundary_stream": "packages.security.privacy_boundary",
    "urlopen_in_boundary": "packages.security.privacy_boundary",
    "guarded_fetch_in_boundary": "packages.security.privacy_boundary",
    "guarded_stream_fetch_in_boundary": "packages.security.privacy_boundary",
    "send_boundary_telemetry": "packages.security.privacy_boundary",
    # FTF-0006-F1: OTLP/HTTP trace export on the telemetry surface.
    "send_boundary_spans": "packages.security.privacy_boundary",
    # FTF-H027-P3b: a reachability probe's connection, admitted and pinned by the boundary.
    "connect_in_boundary": "packages.security.privacy_boundary",
    "gateway_fetch": "packages.litellm_client.gateway_transport",
    "gateway_stream_fetch": "packages.litellm_client.gateway_transport",
    "urlopen": "urllib.request",
    "build_opener": "urllib.request",
    "HTTPConnection": "http.client",
    "HTTPSConnection": "http.client",
    "create_connection": "socket",
    "create_engine": "sqlalchemy",
    # FTF-H027-P4c-B: the platform engine factory -- refused before connecting unless its
    # host:port is declared on `data`, then pinned to the validated address.
    "create_platform_engine": "packages.security.boundary_database",
    # FTF-H027-P4c-C: the acquisition-stage profile check in front of the FTF-H006 guard.
    "acquisition_fetch": "packages.security.acquisition_egress",
    # FTF-1804-F2: name resolution leaves the host too.
    "getaddrinfo": "socket",
    "gethostbyname": "socket",
    "gethostbyname_ex": "socket",
    "gethostbyaddr": "socket",
    "getnameinfo": "socket",
    # The other SQLAlchemy engine factories (see CLOSED_NETWORK_NAMES).
    "engine_from_config": "sqlalchemy",
    "create_async_engine": "sqlalchemy.ext.asyncio",
    "async_engine_from_config": "sqlalchemy.ext.asyncio",
    # asyncio's own stream connections and servers (see CLOSED_NETWORK_NAMES).
    "open_connection": "asyncio",
    "start_server": "asyncio",
    "open_unix_connection": "asyncio",
    "start_unix_server": "asyncio",
    # FTF-H027-P4c-B2: the H006 guard only where no boundary is enforced; refused otherwise.
    "unless_boundary_enforced": "packages.security.boundary_refusal",
}
# Transports whose qualified name is not `<module>.<label>`: a method, or a second spelling of
# a factory the library also exports elsewhere. Label -> qualified names.
TRANSPORT_ALIASES: Mapping[str, tuple[str, ...]] = {
    # FTF-1804-F2: the PostgreSQL driver's own connection (the FTF-H012 database source).
    "psycopg.connect": ("psycopg.connect",),
    "psycopg.Connection.connect": ("psycopg.Connection.connect",),
    "psycopg.AsyncConnection.connect": ("psycopg.AsyncConnection.connect",),
    "create_engine": ("sqlalchemy.engine.create_engine",),
    "engine_from_config": ("sqlalchemy.engine.engine_from_config",),
}
# asyncio's event-loop connection methods. A loop is a value, not an import, so these are
# matched by attribute name in any module that imports asyncio (FTF-1804-F2).
LOOP_METHODS = frozenset(
    {
        "create_connection",
        "create_server",
        "create_datagram_endpoint",
        "create_unix_connection",
        "create_unix_server",
        "sock_connect",
        "sock_accept",
        "sock_sendall",
        "sock_recv",
        "sock_recv_into",
        "sock_recvfrom",
        "sock_recvfrom_into",
        "sock_sendto",
        "sock_sendfile",
        "getaddrinfo",
        "getnameinfo",
    }
)
BOUNDARY_TRANSPORTS = frozenset(
    {
        "boundary_fetch",
        "open_boundary_stream",
        "urlopen_in_boundary",
        "guarded_fetch_in_boundary",
        "guarded_stream_fetch_in_boundary",
        "send_boundary_telemetry",
        "send_boundary_spans",
        "connect_in_boundary",
    }
)
GATEWAY_TRANSPORTS = frozenset({"gateway_fetch", "gateway_stream_fetch"})
GUARD_TRANSPORTS = frozenset({"guarded_fetch", "guarded_stream_fetch"})
PROFILE_TRANSPORTS = frozenset({"acquisition_fetch"})
DATABASE_TRANSPORTS = frozenset(
    {
        "create_engine",
        "create_platform_engine",
        "engine_from_config",
        "create_async_engine",
        "async_engine_from_config",
    }
)
# Every other transport is raw: it reaches whatever destination its caller gives it.
RAW_TRANSPORTS = frozenset(
    {*TRANSPORT_SOURCES, *TRANSPORT_ALIASES, *(f"loop.{m}" for m in LOOP_METHODS)}
    - BOUNDARY_TRANSPORTS
    - GATEWAY_TRANSPORTS
    - GUARD_TRANSPORTS
    - PROFILE_TRANSPORTS
    - DATABASE_TRANSPORTS
)
# Raw transports whose destination, proxy and redirects loopback_gaps() can read from the call.
# Any other raw transport is never proven loopback.
ANALYSED_RAW = frozenset(
    {"urlopen", "build_opener", "HTTPConnection", "HTTPSConnection", "create_connection"}
)

# FTF-1804-F2 -- the scan fails closed on network-capable libraries. A name used from one of
# these libraries in the scanned code must be a transport above, or excluded below with the
# reason it opens nothing; any other name is RED (M15). temporalio is not listed: its own rule
# (temporal_clients) already fails on any import. subprocess is not listed: the network client
# binary it can run (kubectl) has its own rule (cluster_clients).
NETWORK_LIBRARIES = (
    "socket",
    "ssl",
    "http.client",
    "http.server",
    "socketserver",
    "urllib.request",
    "psycopg",
    "psycopg_pool",
    "sqlalchemy",
    "asyncio",
    # FTF-LOOP1B3: anyio (the GitHub thread gate); a closed list below.
    "anyio",
    "httpx",
    "requests",
    "aiohttp",
    "urllib3",
    "boto3",
    "botocore",
    "grpc",
    "redis",
    "asyncpg",
    "websockets",
    "smtplib",
    "ftplib",
    "imaplib",
    "poplib",
    "xmlrpc.client",
    "paramiko",
    "kubernetes",
    # Network paths inside libraries whose other modules are local (MODULE_RULES).
    "logging.handlers",
    "multiprocessing.connection",
    "multiprocessing.managers",
    "torch.hub",
    "torch.distributed",
    "torch.utils.model_zoo",
    "xml.sax",
    # The whole DOM package: minidom's DOMImplementation builds the URI-opening DOMBuilder.
    "xml.dom",
    "logging.config",
    "tokenizers",
    "nntplib",
    "telnetlib",
    "webbrowser",
)
# FTF-1804-F2 (review r1): every module the scanned code imports has a rule. A module (or its
# dotted parent) must be a network library above, a local module below, or a third-party
# runtime below; an import of anything else is RED (M15) until it is classified here.
LOCAL_MODULES: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "__future__",
            "argparse",
            "array",
            "ast",
            "base64",
            "binascii",
            "bisect",
            "codecs",
            "collections",
            "configparser",
            "contextlib",
            "contextvars",
            "copy",
            "csv",
            "dataclasses",
            "datetime",
            "decimal",
            # FTF-H012-P4: parsedate_to_datetime (a Retry-After HTTP-date); parsing only.
            "email.utils",
            "enum",
            "errno",
            "fcntl",
            "fnmatch",
            "fractions",
            "functools",
            "hashlib",
            "hmac",
            "io",
            "ipaddress",
            "itertools",
            "json",
            "math",
            "operator",
            "os",
            "pathlib",
            "platform",
            "re",
            "secrets",
            "shutil",
            "stat",
            "struct",
            "sys",
            "tarfile",
            "tempfile",
            "time",
            "tomllib",
            "traceback",
            "types",
            "typing",
            "unicodedata",
            "uuid",
            "warnings",
            "weakref",
            "zipfile",
            "zlib",
            "threading",
            "signal",
            "resource",
        ),
        "standard library: computation, files, processes and the interpreter -- no network API",
    ),
    "select": "waits for a descriptor the code already holds to become ready (the Axolotl "
    "supervisor's guard status pipe); it opens no descriptor and no connection",
    "subprocess": "runs local child programs: kubectl (a cluster client, its own rule "
    "cluster_clients), git with local subcommands only (version, rev-parse, the local "
    "repository connector's reads), the node helper scripts of the TypeScript/JavaScript "
    "discovery, nvidia-smi, the Axolotl trainer and its guard, the vLLM engine and the vLLM "
    "probe interpreter; a child's own sockets are outside this static scan (docs section 5)",
    "importlib": "importlib.metadata reads installed package versions; a literal "
    "import_module/__import__ is judged as an import of the module it names (FTF-1804-F2-F1), "
    "and a computed name is outside this static scan (docs section 5)",
    "logging": "local log records; its network paths, `logging.handlers` and the "
    "`logging.config.listen` socket, are network libraries",
    "sqlite3": "an embedded database in a local file (the streaming split leakage scan's "
    "per-run work directory, FTF-0513-F1); opens no connection",
    "concurrent.futures": "runs callables in local threads or child processes; opens no "
    "connection",
    "urllib.parse": "parses URLs; opens nothing",
    "urllib.error": "exception types",
    "http": "status codes (http.HTTPStatus); `http.client` and `http.server` are network libraries",
    "xml": "parses XML text (xml.etree, xml.parsers); `xml.sax` and `xml.dom` (whose "
    "DOMBuilder, reachable from minidom, opens a system ID by URL) are network libraries",
    "yaml": "parses YAML text; opens nothing",
    "jinja2": "renders templates; opens nothing",
    "itsdangerous": "signs and verifies tokens; opens nothing",
    "authlib.jose": "JOSE / JWT cryptography; the OIDC calls go through urlopen_in_boundary",
    "fastapi": "the inbound API framework; this map documents outbound paths",
    # FTF-0006-F1: spans are recorded in process; the only exporter is BoundarySpanExporter,
    # whose transport (send_boundary_spans / guarded_fetch_in_boundary) is a call site here.
    "opentelemetry": "the OpenTelemetry API and SDK (tracer, span processor, sampler); no "
    "exporter of the SDK's own is used, so it opens nothing",
    "safetensors": "reads and writes tensor files; opens nothing",
    "torch": "tensors on the local device; the network paths it has that this code could "
    "reach (`torch.hub`, `torch.distributed`, `torch.utils.model_zoo`) are network libraries",
}
# Local modules allowed only in the importers named here (importer, module) -> why: a foreign
# function call can reach libc's socket API directly, which this static scan cannot follow, so
# each importer is a reviewed decision.
SCOPED_LOCAL_MODULES: Mapping[tuple[str, str], str] = {
    ("workers.training.adapters.axolotl_adapter.trainer_guard", "ctypes"): "calls libc's prctl "
    "(PR_SET_PDEATHSIG) on the trainer guard's own process; no socket",
    ("workers.evaluation.adapters.inspect_adapter.runtime_bridge", "ctypes"): "reads libc's "
    "`environ` (the C environment a child inherits) to check what git will see; no socket",
    ("workers.data.streaming_split_leakage", "multiprocessing"): "the spawn context of a local "
    "ProcessPoolExecutor (pipes to its own workers); `multiprocessing.connection` listeners "
    "and managers, which can open sockets, are not used",
}
# Libraries that make network calls of their own (a model hub download, an evaluation
# provider, an inbound server) which this map does not inventory: listed so each is a
# reviewed decision, with the control that governs it (docs section 5).
RUNTIME_LIBRARIES: Mapping[str, str] = {
    "transformers": "can download from the Hugging Face hub on its own; model loading runs "
    "from verified local files under the network policy (FTF-0902)",
    "peft": "can download adapters from the hub on its own; same control as transformers",
    "axolotl": "the training runtime (a child process in production); the network policy "
    "(FTF-0902, FTF-H027-P3a) governs it",
    "vllm": "the serving engine; its own calls are governed by the network policy",
    "inspect_ai": "the evaluation runtime; its own calls are governed by the Inspect runtime "
    "guard (C-EVAL-01)",
    "uvicorn": "the inbound ASGI server; this map documents outbound paths",
    # FTF-0006-F1.
    "prometheus_client": "the metrics registry and its loopback-only inbound listener "
    "(start_http_server on SOVRA_METRICS_BIND, refused off loopback); it makes no outbound call",
}
# Libraries judged by a closed list instead of name by name: only these names open a
# connection, so everything else they export is not a network use.
CLOSED_NETWORK_NAMES: Mapping[str, tuple[frozenset[str], str]] = {
    "tokenizers": (
        frozenset({"from_pretrained"}),
        "tokenizers reaches the network only to download a tokenizer from the Hugging Face hub "
        "(from_pretrained); from_file, from_str, encode and the rest work on local data",
    ),
    "asyncio": (
        frozenset({"open_connection", "start_server", "open_unix_connection", "start_unix_server"}),
        "asyncio opens a connection or a listener only through these functions and the event "
        "loop's create_*/sock_* methods (LOOP_METHODS); run, sleep, gather, to_thread and the "
        "rest schedule work and open nothing",
    ),
    "anyio": (
        frozenset(
            {
                "connect_tcp",
                "connect_unix",
                "create_tcp_listener",
                "create_unix_listener",
                "create_udp_socket",
                "create_connected_udp_socket",
                "create_unix_datagram_socket",
                "create_connected_unix_datagram_socket",
                "getaddrinfo",
                "getnameinfo",
                "wait_socket_readable",
                "wait_socket_writable",
                "wait_readable",
                "wait_writable",
                "run_process",
                "open_process",
            }
        ),
        "anyio opens a connection, a listener or a name lookup only through these functions "
        "(and runs a child process only through run_process/open_process); CapacityLimiter, "
        "fail_after, to_thread and the rest schedule and bound work and open nothing",
    ),
    "sqlalchemy": (
        frozenset(
            {
                "create_engine",
                "engine_from_config",
                "create_async_engine",
                "async_engine_from_config",
            }
        ),
        "SQLAlchemy connects only through an engine, and an engine comes only from these "
        "factories; a .connect()/.begin() on an engine cannot be followed back to its factory "
        "in general, so the factories are the transports and the rest (types, constructs, "
        "sessions over an engine, errors) opens nothing",
    ),
}
# Names in a name-by-name library that open nothing, anywhere: name (or dotted prefix) -> why.
NON_NETWORK: Mapping[str, str] = {
    "socket.gaierror": "an exception type",
    "socket.AF_INET": "an address-family constant",
    "socket.AF_INET6": "an address-family constant",
    "socket.AF_UNIX": "an address-family constant",
    "socket.IPPROTO_TCP": "a protocol constant",
    "socket.SHUT_RDWR": "a shutdown-mode constant",
    "socket.SHUT_RD": "a shutdown-mode constant",
    "socket.MSG_DONTWAIT": "a receive-flag constant",
    "socket.SOCK_STREAM": "a socket-type constant",
    "socket.SOL_SOCKET": "a socket-option level constant",
    "socket.SO_ACCEPTCONN": "a socket-option constant",
    "ssl.SSLError": "an exception type",
    "ssl.SSLCertVerificationError": "an exception type",
    "ssl.SSLContext": "TLS settings; it wraps a socket a transport opened and opens none",
    "ssl.create_default_context": "builds TLS settings; opens nothing",
    "http.client.HTTPException": "an exception type",
    "http.client.IncompleteRead": "an exception type",
    "http.client.HTTPMessage": "the header type of a response a transport received",
    "http.client.HTTPResponse": "the type of a response a transport received",
    "http.server.BaseHTTPRequestHandler": "the base class of a request handler; it serves "
    "requests a listener accepted and opens nothing itself",
    "urllib.request.Request": "a request object; opens nothing until a transport sends it",
    "urllib.request.ProxyHandler": "opener configuration; opens nothing",
    "urllib.request.HTTPRedirectHandler": "opener configuration; opens nothing",
    "urllib.request.HTTPHandler": "opener configuration; the opener (build_opener, a transport) "
    "sends through it, and the connection class it is given is recorded as its own transport",
    "urllib.request.HTTPSHandler": "opener configuration; the opener (build_opener, a transport) "
    "sends through it, and the connection class it is given is recorded as its own transport",
    "urllib.request.OpenerDirector": "the type an opener (build_opener, a transport) returns",
    "psycopg.Error": "an exception type",
    "psycopg.errors": "exception types",
    "psycopg.sql": "query composition; it renders SQL text and opens nothing",
    "psycopg.IsolationLevel": "an enumeration",
    "psycopg.conninfo": "parses and builds connection strings; opens nothing",
    "psycopg.Connection": "the connection class as a type; psycopg.Connection.connect is the "
    "transport",
}
# Uses in one module only (module, name) -> why: names that can open a socket in general but
# provably do not here. A new module using the same name is RED again.
SCOPED_NON_NETWORK: Mapping[tuple[str, str], str] = {
    ("app.datasets.source_postgres", "socket.socket"): "wraps a duplicate of libpq's own "
    "descriptor (socket(fileno=dup)) only to shut it down when the step's time budget is spent "
    "(FTF-H012-P3-F1); it neither connects nor listens",
    ("workers.evaluation.adapters.inspect_adapter.runtime_bridge", "socket"): "reads the "
    "AF_UNIX constant off the module (getattr); opens nothing",
    ("workers.evaluation.adapters.inspect_adapter.runtime_bridge", "socket.socket"): "wraps an "
    "already-open descriptor (socket(fileno=dup)) to read its family and listening state, and "
    "annotates such a socket; it neither connects nor listens",
    ("app.config.docker_local_stack", "http.server.ThreadingHTTPServer"): "an inbound "
    "health listener for the local stack (--serve); this map documents outbound paths, and "
    "ingress is governed by the network policy (FTF-0902)",
    (
        "workers.deploy.adapters.vllm_adapter.vllm_serving_controller",
        "http.server.ThreadingHTTPServer",
    ): "the "
    "controller's inbound health listener; this map documents outbound paths, and ingress is "
    "governed by the network policy (FTF-0902)",
    (
        "workers.deploy.adapters.vllm_adapter.serving_front",
        "http.server.ThreadingHTTPServer",
    ): "the bounded serving front's inbound listener (FTF-1003-P3); its one outbound path is "
    "the loopback relay to its own engine (create_connection, flow F37, loopback proven); "
    "ingress is governed by the network policy (FTF-0902)",
    ("workers.deploy.adapters.vllm_adapter.serving_front", "socket.socket"): "annotates "
    "sockets the listener accepted or create_connection opened; it neither connects nor listens",
    # FTF-H027-P3b: only the type of the connection the readiness probe opened (annotations);
    # the connection itself is socket.create_connection / connect_in_boundary.
    ("app.config.docker_local_stack", "socket.socket"): "annotates the connection a probe "
    "connector returns (create_connection or connect_in_boundary opened it); never called",
    ("packages.security.privacy_boundary", "socket.socket"): "annotates the connection "
    "connect_in_boundary returns (socket.create_connection opened it); never called",
    # FTF-H027-P3c-2: the evidence collector's own loopback listener, which only accepts and
    # counts the connections its refused dials must NOT make; it never connects anywhere.
    (
        "app.services.private_boundary_evidence",
        "socket.socket",
    ): "the collector's listener, bound to "
    "a loopback port the manifest does not declare; it accepts and counts, and never connects",
}
TRANSPORT_MODULES = frozenset(
    {
        "packages.security.outbound_guard",
        "packages.security.privacy_boundary",
        "packages.security.boundary_database",
        "packages.security.acquisition_egress",
        "packages.security.boundary_refusal",
    }
)
UNBOUNDED_ROUTES = frozenset({"guard", "raw"})
# Routes whose destination can be outside the deployment under a non-strict profile.
LEAVING_ROUTES = UNBOUNDED_ROUTES | {"profile_checked"}
ROUTES = frozenset(
    {
        "boundary",
        "boundary_or_guard",
        "guard",
        "profile_checked",
        "refused_when_enforced",
        "raw",
        "database",
        "transport",
    }
)
# FTF-H027-P4c-B2 (Control-plane ruling): a site whose sole transport is the refusing helper.
REFUSED_SECTION = "### Refused under an enforced boundary"
CATEGORIES = ("source", "browser", "control", "data", "history", "model", "telemetry")
CROSSES = frozenset(
    {
        "content",
        "reference_only",
        "identity_only",
        "secret_only",
        "health_only",
        "telemetry_only",
    }
)
WIRINGS = frozenset({"live", "library-only"})
STRICT_PROFILES = frozenset({"zero_egress", "air_gapped"})
OUTSIDE_DEPLOYMENT = "TB5"
# Deployment settings that name where a surface's traffic goes. Each name must be read by the
# code (check_route_settings), so the list cannot name a setting that does not exist.
ROUTE_SETTINGS: Mapping[str, str] = {
    "SOVRA_LITELLM_GATEWAY_URL": "gateway",
    "SOVRA_OIDC_TOKEN_ENDPOINT": "identity",
    "SOVRA_OIDC_JWKS_URI": "identity",
    "SOVRA_UPLOAD_S3_ENDPOINT": "data",
    "SOVRA_EVALUATION_S3_ENDPOINT": "data",
    "SOVRA_DATABASE_URL": "data",
}
# The deployed profile's settings: the private boundary names the committed manifest, as the
# CI jobs set it (FTF-H027-P4 ruling 4). The repository commits no other setting for the API.
DEPLOYED_ENV: Mapping[str, str] = {pb.BOUNDARY_ENV_VAR: "infra/policies/private_data_plane.yaml"}
TOP_KEYS = {
    "version",
    "written_against",
    "profile",
    "surfaces",
    "flows",
    "route_groups",
    "entry_points",
    "call_sites",
    "cluster_clients",
    "temporal_clients",
    "strict_privacy",
    "boundary_measurements",
}
# FTF-H027-P3c-2 (Control-plane ruling, 2026-12-08): the per-deployment evidence collector is a
# boundary measurement, an operator-run command that dials every surface on purpose. Its call
# sites are listed in the page's own `boundary_measurements` section (what each sends, when, by
# whom) instead of as call_sites rows, because one site dials every surface and no single
# surface or flow describes it. Scoped to this one module, and exact:
#   * every site of the module in code is in that section with its transports, and no other;
#   * `_lookup` (the resolver query for one fixed public name) is not a strict-privacy blocker;
#     the same call in any other function of the module, or anywhere else, still is;
#   * any other site of the module is judged like every site: a raw one must be proven
#     loopback (the control dial is) or it is a blocker.
# Nothing here exempts the module's imports from the liveness model.
MEASUREMENT_MODULE = "app.services.private_boundary_evidence"
MEASUREMENT_LOOKUP = (MEASUREMENT_MODULE, "_lookup")
MEASUREMENT_HAND_FIELDS = ("sends", "when", "by")


def measurement_sites(doc: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The page's boundary_measurements sites by symbol (empty when the section is absent or
    names another module)."""
    section = doc.get("boundary_measurements")
    if not isinstance(section, Mapping) or section.get("module") != MEASUREMENT_MODULE:
        return {}
    return {str(s.get("symbol")): s for s in section.get("sites") or [] if isinstance(s, Mapping)}


Files = dict[str, str]


# -- the repository, as data ---------------------------------------------------------------------


def repository_files() -> Files:
    files: Files = {}
    for root in SCAN_ROOTS:
        for p in sorted((ROOT / root).rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            if "/tests/" in f"/{rel}" or "/alembic/" in rel or "__pycache__" in rel:
                continue
            files[rel] = p.read_text(encoding="utf-8", errors="replace")
    return files


def module_name(rel: str) -> str:
    dotted = rel[: -len(".py")].replace("/", ".")
    if dotted.startswith("apps.api."):
        dotted = dotted[len("apps.api.") :]
    return dotted[: -len(".__init__")] if dotted.endswith(".__init__") else dotted


def _module_index(files: Files) -> dict[str, str]:
    return {module_name(rel): rel for rel in files}


def _trees(files: Files) -> dict[str, ast.Module]:
    out: dict[str, ast.Module] = {}
    for rel, text in files.items():
        try:
            out[rel] = ast.parse(text)
        except SyntaxError:
            continue
    return out


def _qualified(node: ast.AST, names: Mapping[str, str], modules: Mapping[str, str]) -> str | None:
    """The fully qualified dotted name an expression refers to, through this file's imports."""
    attrs: list[str] = []
    while isinstance(node, ast.Attribute):
        attrs.insert(0, node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    if node.id in names:
        base = names[node.id]
    elif node.id in modules:
        base = modules[node.id]
    else:
        return None
    return ".".join([base, *attrs])


def _import_maps(tree: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    names: dict[str, str] = {}
    modules: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for a in node.names:
                names[a.asname or a.name] = f"{node.module}.{a.name}"
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    modules[a.asname] = a.name
                else:
                    root = a.name.split(".")[0]
                    modules[root] = root
    return names, modules


@dataclass
class CallSite:
    transports: set[str] = field(default_factory=set)
    surfaces: set[str] = field(default_factory=set)
    # Raw sites only: why the site is NOT provably loopback to a process this caller started
    # (Control-plane ruling, 2026-12-02); an empty list means it is proven, and then it does not
    # block the strict claim.
    loopback_gaps: list[str] = field(default_factory=list)


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_URL = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:/|$)")
GAP_HOST = "the destination is not a loopback literal in this definition (it can be configured)"
GAP_PROXY = "a proxy from the environment may be used"
GAP_REDIRECT = "redirects are followed"


def _is_loopback_literal(node: ast.AST | None, constants: Mapping[str, object]) -> bool:
    value: object = None
    if isinstance(node, ast.Constant):
        value = node.value
    elif isinstance(node, ast.Name):
        value = constants.get(node.id)
    return isinstance(value, str) and (value in LOOPBACK_HOSTS or bool(LOOPBACK_URL.match(value)))


def _no_redirect_handlers(tree: ast.Module) -> set[str]:
    """Module classes that subclass HTTPRedirectHandler and whose redirect_request only
    returns None (so no redirect is followed)."""
    out: set[str] = set()
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        if not any(
            (isinstance(b, ast.Attribute) and b.attr == "HTTPRedirectHandler")
            or (isinstance(b, ast.Name) and b.id == "HTTPRedirectHandler")
            for b in cls.bases
        ):
            continue
        for fn in cls.body:
            if (
                isinstance(fn, ast.FunctionDef)
                and fn.name == "redirect_request"
                and all(
                    isinstance(st, ast.Return)
                    and (
                        st.value is None
                        or (isinstance(st.value, ast.Constant) and st.value.value is None)
                    )
                    for st in fn.body
                    if not (isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant))
                )
            ):
                out.add(cls.name)
    return out


def loopback_gaps(
    tree: ast.Module,
    top: ast.AST,
    transport_of: Callable[[ast.AST], str | None],
    constants: Mapping[str, object],
) -> list[str]:
    """Shown statically, or not: every raw call in this definition reaches a loopback literal
    host, uses no proxy and follows no redirect."""
    gaps: set[str] = set()
    no_redirect = _no_redirect_handlers(tree)
    for call in (n for n in ast.walk(top) if isinstance(n, ast.Call)):
        kind = transport_of(call.func)
        if kind == "create_connection":
            first = call.args[0] if call.args else None
            host = first.elts[0] if isinstance(first, ast.Tuple) and first.elts else None
            if not _is_loopback_literal(host, constants):
                gaps.add(GAP_HOST)
        elif kind in ("HTTPConnection", "HTTPSConnection"):
            if not _is_loopback_literal(call.args[0] if call.args else None, constants):
                gaps.add(GAP_HOST)
        elif kind == "urlopen":
            gaps |= {GAP_PROXY, GAP_REDIRECT}
            if not _is_loopback_literal(call.args[0] if call.args else None, constants):
                gaps.add(GAP_HOST)
        elif kind == "build_opener":
            handlers = list(call.args)
            if not any(
                isinstance(h, ast.Call)
                and getattr(h.func, "attr", getattr(h.func, "id", "")) == "ProxyHandler"
                and len(h.args) == 1
                and isinstance(h.args[0], ast.Dict)
                and not h.args[0].keys
                for h in handlers
            ):
                gaps.add(GAP_PROXY)
            if not any(
                (isinstance(h, ast.Name) and h.id in no_redirect)
                or (
                    isinstance(h, ast.Call)
                    and isinstance(h.func, ast.Name)
                    and h.func.id in no_redirect
                )
                for h in handlers
            ):
                gaps.add(GAP_REDIRECT)
            # An opener carries no destination: the URL comes from its callers.
            gaps.add(GAP_HOST)
    # Any other raw transport, called or only referenced (a default argument, a stored
    # factory), has a destination this definition does not show (FTF-1804-F2).
    for node in ast.walk(top):
        kind = transport_of(node)
        if kind in RAW_TRANSPORTS and kind not in ANALYSED_RAW:
            gaps.add(GAP_HOST)
    return sorted(gaps)


def _surface_literal(call: ast.Call, constants: Mapping[str, object]) -> str | None:
    value: ast.AST | None = None
    for kw in call.keywords:
        if kw.arg == "surface":
            value = kw.value
    if value is None and len(call.args) >= 2:
        value = call.args[1]
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    if isinstance(value, ast.Name) and isinstance(constants.get(value.id), str):
        return str(constants[value.id])
    return None


TRANSPORT_FULL: Mapping[str, str] = {
    **{f"{src}.{name}": name for name, src in TRANSPORT_SOURCES.items()},
    **{q: label for label, qs in TRANSPORT_ALIASES.items() for q in qs},
}


def _resolver(files: Files) -> Callable[[str | None], str | None]:
    """Maps a fully qualified name to the transport it is, following re-exports (a name another
    repository module imported and so offers under its own path), or None."""
    index = _module_index(files)
    trees = _trees(files)
    maps = {module_name(rel): _import_maps(tree)[0] for rel, tree in trees.items()}

    def resolve(qualified: str | None, depth: int = 0) -> str | None:
        while qualified is not None and depth < 8:
            if qualified in TRANSPORT_FULL:
                return TRANSPORT_FULL[qualified]
            module, _, attr = qualified.rpartition(".")
            if module not in index or attr not in maps.get(module, {}):
                return None
            qualified, depth = maps[module][attr], depth + 1
        return None

    return resolve


def _in_library(qualified: str, library: str) -> bool:
    return qualified == library or qualified.startswith(library + ".")


def _imports_library(names: Mapping[str, str], modules: Mapping[str, str], library: str) -> bool:
    return any(_in_library(v, library) for v in (*names.values(), *modules.values()))


def derive_call_sites(files: Files) -> dict[tuple[str, str], CallSite]:
    """Every top-level definition that references a transport, by any spelling the imports
    allow: a plain, aliased, lazy or dotted import, or a name another module re-exports."""
    resolve = _resolver(files)
    sites: dict[tuple[str, str], CallSite] = {}
    for rel, tree in _trees(files).items():
        me = module_name(rel)
        names, modules = _import_maps(tree)
        own = {n.name for n in tree.body if isinstance(n, ast.FunctionDef | ast.ClassDef)}
        constants: dict[str, object] = {}
        for n in tree.body:
            if (
                isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and isinstance(n.value, ast.Constant)
            ):
                constants[n.targets[0].id] = n.value.value

        uses_asyncio = _imports_library(names, modules, "asyncio")

        def transport_of(
            node: ast.AST,
            names: Mapping[str, str] = names,
            modules: Mapping[str, str] = modules,
            own: set[str] = own,
            me: str = me,
            uses_asyncio: bool = uses_asyncio,
        ) -> str | None:
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                return None
            if not isinstance(node, ast.Name | ast.Attribute):
                return None
            qualified = _qualified(node, names, modules)
            if qualified is None and isinstance(node, ast.Name) and node.id in own:
                qualified = f"{me}.{node.id}"
            if (
                qualified is None
                and uses_asyncio
                and isinstance(node, ast.Attribute)
                and node.attr in LOOP_METHODS
            ):
                return f"loop.{node.attr}"
            return resolve(qualified)

        for top in tree.body:
            symbol = getattr(top, "name", None) or "<module>"
            for node in ast.walk(top):
                name = transport_of(node)
                if name is None or TRANSPORT_FULL.get(f"{me}.{symbol}") == name:
                    continue
                sites.setdefault((me, symbol), CallSite()).transports.add(name)
            if (me, symbol) not in sites:
                continue
            for node in ast.walk(top):
                if isinstance(node, ast.Call):
                    callee = transport_of(node.func)
                    if callee in BOUNDARY_TRANSPORTS:
                        literal = _surface_literal(node, constants)
                        if literal is not None:
                            sites[(me, symbol)].surfaces.add(literal)
                    if callee in GATEWAY_TRANSPORTS:
                        sites[(me, symbol)].surfaces.add("gateway")
            site = sites[(me, symbol)]
            if derive_route(me, site.transports) == "raw":
                site.loopback_gaps = loopback_gaps(tree, top, transport_of, constants)
    return sites


def loopback_statement(gaps: list[str]) -> str:
    return "proven" if not gaps else "not proven: " + "; ".join(gaps)


def derive_route(module: str, transports: set[str]) -> str:
    if module in TRANSPORT_MODULES:
        return "transport"
    if transports <= DATABASE_TRANSPORTS:
        return "database"
    if transports == {"unless_boundary_enforced"}:
        # The helper is the only path to a transport in this definition (structural): under
        # an enforced boundary it refuses before any transport exists.
        return "refused_when_enforced"
    bounded = transports & (BOUNDARY_TRANSPORTS | GATEWAY_TRANSPORTS)
    if bounded:
        unbounded = transports & (GUARD_TRANSPORTS | RAW_TRANSPORTS)
        if unbounded or transports & GATEWAY_TRANSPORTS:
            return "boundary_or_guard"
        return "boundary"
    if transports & PROFILE_TRANSPORTS and not transports & RAW_TRANSPORTS:
        return "profile_checked"
    if transports & GUARD_TRANSPORTS:
        return "guard"
    return "raw"


def derive_route_groups(files: Files) -> dict[str, str]:
    tree = ast.parse(files[MAIN])
    names, _ = _import_maps(tree)
    groups: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "include_router"
            and node.args
            and isinstance(node.args[0], ast.Call)
            and isinstance(node.args[0].func, ast.Name)
        ):
            builder = node.args[0].func.id
            groups[builder] = names.get(builder, "?").rsplit(".", 1)[0]
    return groups


def _is_entry(rel: str, text: str) -> bool:
    if not (rel.startswith("apps/api/app/") or rel.startswith("workers/")):
        return False
    return rel.endswith("/__main__.py") or '__name__ == "__main__"' in text


def derive_entry_points(files: Files) -> dict[str, list[str]]:
    trees = _trees(files)
    out: dict[str, list[str]] = {}
    for rel, text in files.items():
        if not _is_entry(rel, text) or rel not in trees:
            continue
        commands = {
            str(n.args[0].value)
            for n in ast.walk(trees[rel])
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "add_parser"
            and n.args
            and isinstance(n.args[0], ast.Constant)
        }
        out[module_name(rel)] = sorted(commands)
    return out


def derive_cluster_clients(files: Files) -> set[str]:
    return {
        module_name(rel)
        for rel, tree in _trees(files).items()
        if any(isinstance(n, ast.Constant) and n.value == "kubectl" for n in ast.walk(tree))
    }


def derive_temporal_clients(files: Files) -> set[str]:
    found: set[str] = set()
    for rel, tree in _trees(files).items():
        for n in ast.walk(tree):
            mods = (
                [a.name for a in n.names]
                if isinstance(n, ast.Import)
                else [n.module or ""]
                if isinstance(n, ast.ImportFrom)
                else []
            )
            if any(m == "temporalio" or m.startswith("temporalio.") for m in mods):
                found.add(module_name(rel))
    return found


def _imports(rel: str, tree: ast.Module, index: Mapping[str, str]) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        candidates: list[str] = []
        if isinstance(node, ast.Import):
            candidates = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            candidates = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "import_module":
            if node.args and isinstance(node.args[0], ast.Constant):
                candidates = [str(node.args[0].value)]
        for dotted in candidates:
            if dotted in index:
                found.add(dotted)
    return found


def derive_reached(files: Files) -> set[str]:
    """Every module an entry point (the API app factory or a `__main__` module) imports,
    directly or through other modules."""
    index = _module_index(files)
    trees = _trees(files)
    graph = {module_name(rel): _imports(rel, tree, index) for rel, tree in trees.items()}
    starts = {"app.main"} | set(derive_entry_points(files))
    seen: set[str] = set()
    stack = list(starts)
    while stack:
        m = stack.pop()
        if m in seen:
            continue
        seen.add(m)
        stack.extend(graph.get(m, ()))
    return seen


def security_boundaries() -> set[str]:
    text = SECURITY_DOC.read_text(encoding="utf-8")
    return set(re.findall(r"^\| (TB\d+) \|", text, re.M))


def mounted_endpoint_modules() -> set[str]:
    """Build the real API app (no database is opened) and return the module of every mounted
    route's endpoint."""
    from fastapi.routing import APIRoute

    env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app@db.internal:5432/sovra",
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_ISSUER": "http://idp.internal.example",
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
        "SOVRA_OIDC_REDIRECT_URI": "http://factory.internal.example/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "http://idp.internal.example/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": "http://idp.internal.example/token",
        "SOVRA_OIDC_JWKS_URI": "http://idp.internal.example/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "http://factory.internal.example",
        # Generated per run: the app reads these two at start; nothing here is a credential.
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": uuid.uuid4().hex,
        "SOVRA_SESSION_SIGNING_KEY_VALUE": uuid.uuid4().hex,
    }
    saved = {k: os.environ.get(k) for k in [*env, pb.BOUNDARY_ENV_VAR]}
    os.environ.update(env)
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    try:
        import app.main as main_module

        app = main_module.create_app()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    found: set[str] = set()

    def walk(routes: list[Any]) -> None:
        for route in routes:
            if isinstance(route, APIRoute):
                found.add(route.endpoint.__module__)
            elif getattr(route, "original_router", None) is not None:
                # FastAPI 0.141 keeps an included router as a wrapper around the original.
                walk(list(route.original_router.routes))
            elif isinstance(getattr(route, "routes", None), list):
                walk(route.routes)

    walk(list(app.routes))
    return found


def mounted_mismatch(group_modules: set[str], mounted: set[str]) -> tuple[list[str], list[str]]:
    """(modules with a mounted route but no mapped group, mapped groups with no mounted route)."""
    return sorted(mounted - group_modules), sorted(group_modules - mounted)


# -- the page ------------------------------------------------------------------------------------


def map_block(text: str) -> dict[str, Any]:
    match = re.search(r"```yaml data-flow-map\n(.*?)\n```", text, re.S)
    if match is None:
        raise ValueError("data-flow-map block missing")
    data = yaml.safe_load(match.group(1))
    if not isinstance(data, dict):
        raise ValueError("data-flow-map block malformed")
    return data


EDGE = re.compile(r"^\s*([A-Za-z][\w]*)(?:\[[^\]]*\])?\s*-->\|\s*(F\d+)\s*\|\s*([A-Za-z][\w]*)")


def mermaid_edges(text: str) -> list[tuple[str, str, str]]:
    edges: list[tuple[str, str, str]] = []
    for block in re.findall(r"```mermaid\n(.*?)\n```", text, re.S):
        for line in block.splitlines():
            m = EDGE.match(line)
            if m:
                edges.append((m.group(1), m.group(2), m.group(3)))
            elif "-->" in line or "---" in line or "-.->" in line:
                edges.append(("?", line.strip(), "?"))
    return edges


# -- the strict-privacy statement ----------------------------------------------------------------


def load_manifest(manifest_text: str) -> pb.PrivateBoundary:
    """The manifest through the product's own loader (repeated keys refused)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "boundary.yaml"
        path.write_text(manifest_text, encoding="utf-8")
        return pb.load_private_boundary(path)


@dataclass(frozen=True)
class Inventory:
    call_sites: dict[tuple[str, str], CallSite]


def strict_privacy_blockers(
    doc: Mapping[str, Any],
    manifest_text: str,
    inventory: Inventory,
    env: Mapping[str, str],
) -> list[str]:
    """Why the strict privacy claim cannot be made for this configuration, sorted; empty when
    it can. Computed from the manifest, the code inventory and the deployment settings; the
    page only supplies what it documents."""
    blockers: set[str] = set()
    try:
        boundary = load_manifest(manifest_text)
    except pb.PrivacyBoundaryError:
        return ["manifest_invalid"]
    if boundary.profile not in STRICT_PROFILES:
        blockers.add(f"profile_not_strict:{boundary.profile}")
    profile = doc.get("profile") or {}
    if profile.get("digest") != pb.boundary_digest(boundary):
        blockers.add("map_not_for_this_manifest")
    surfaces = doc.get("surfaces") or {}
    for surface in pb.BOUNDARY_SURFACES:
        declared = {e.name for e in boundary.surfaces[surface]}
        documented = set((surfaces.get(surface) or {}).get("endpoints") or [])
        for name in sorted(declared - documented):
            blockers.add(f"undocumented_route:{surface}/{name}")
        for name in sorted(documented - declared):
            blockers.add(f"stale_route:{surface}/{name}")
    documented_sites = {
        (str(c.get("module")), str(c.get("symbol"))) for c in doc.get("call_sites") or []
    }
    measured = measurement_sites(doc)
    for key, site in inventory.call_sites.items():
        if key[0] == MEASUREMENT_MODULE:
            if key[1] not in measured:
                blockers.add(f"undocumented_call_site:{key[0]}::{key[1]}")
        elif key not in documented_sites:
            blockers.add(f"undocumented_call_site:{key[0]}::{key[1]}")
        route = derive_route(key[0], site.transports)
        if route in UNBOUNDED_ROUTES and not (route == "raw" and not site.loopback_gaps):
            if key == MEASUREMENT_LOOKUP and site.transports == {"getaddrinfo"}:
                # The one measured resolver query (listed in boundary_measurements).
                continue
            blockers.add(f"outside_boundary:{key[0]}::{key[1]}")
    if not env.get(pb.BOUNDARY_ENV_VAR):
        # Without it every boundary_or_guard site runs on the guard alone (risk R15).
        blockers.add("boundary_not_enforced")
    for setting, surface in ROUTE_SETTINGS.items():
        url = env.get(setting)
        if not url:
            continue
        if surface == "data" and url.split(":", 1)[0].startswith("postgresql"):
            parts = re.match(r"[^:]+://(?:[^@/]*@)?([^:/]+)(?::(\d+))?", url)
            host, port = (parts.group(1), int(parts.group(2) or 5432)) if parts else ("", 0)
            inside = any(
                e.scheme == "tcp" and (e.host, e.port) == (host, port)
                for e in boundary.surfaces["data"]
            )
        else:
            kind = pb.classify_destination(boundary, surface, url).destination.kind
            inside = kind == "internal"
        if not inside:
            blockers.add(f"external_route:{setting}")
    for flow_id, flow in (doc.get("flows") or {}).items():
        if (
            isinstance(flow, Mapping)
            and flow.get("crosses") == "content"
            and flow.get("trust_boundary") == OUTSIDE_DEPLOYMENT
        ):
            blockers.add(f"content_leaves_deployment:{flow_id}")
    return sorted(blockers)


# -- checks --------------------------------------------------------------------------------------


@dataclass
class Derived:
    files: Files
    call_sites: dict[tuple[str, str], CallSite]
    route_groups: dict[str, str]
    entry_points: dict[str, list[str]]
    reached: set[str]
    cluster_clients: set[str]
    temporal_clients: set[str]
    public_sites: set[tuple[str, str]]
    # FTF-1804-F2: "module: name (library)" for each network-library name with no rule, and
    # each scoped exclusion that no longer matches a use.
    unruled_network_uses: list[str] = field(default_factory=list)
    unclassified_imports: list[str] = field(default_factory=list)
    stale_scoped_locals: list[str] = field(default_factory=list)
    unparsable: list[str] = field(default_factory=list)
    stale_exclusions: list[str] = field(default_factory=list)


PUBLIC_DEFAULT = re.compile(r"^(?:https://)?(?:[a-z0-9-]+\.)+(?:com|co|io|org|ai|net)/?$")
PRIVATE_NAME = re.compile(r"\.(?:internal|local)(?:/|:|$)|example\.(?:com|org|net)")


def derive_public_sites(
    files: Files, sites: Mapping[tuple[str, str], CallSite]
) -> set[tuple[str, str]]:
    """The unbounded call sites whose module, or a module it imports, sets a module-level
    `*DEFAULT*` destination to a public host: their traffic leaves the deployment (TB5)."""
    index = _module_index(files)
    trees = _trees(files)
    graph = {module_name(rel): _imports(rel, tree, index) for rel, tree in trees.items()}
    public: set[str] = set()
    for rel, tree in trees.items():
        for n in tree.body:
            if (
                isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and "DEFAULT" in n.targets[0].id
                and isinstance(n.value, ast.Constant)
                and isinstance(n.value.value, str)
                and PUBLIC_DEFAULT.match(n.value.value)
                and not PRIVATE_NAME.search(n.value.value)
            ):
                public.add(module_name(rel))
    out: set[tuple[str, str]] = set()
    for key, site in sites.items():
        if derive_route(key[0], site.transports) not in LEAVING_ROUTES:
            continue
        seen: set[str] = set()
        stack = [key[0]]
        while stack:
            m = stack.pop()
            if m in seen:
                continue
            seen.add(m)
            stack.extend(graph.get(m, ()))
        if seen & public:
            out.add(key)
    return out


def _library_of(qualified: str) -> str | None:
    for library in sorted(NETWORK_LIBRARIES, key=len, reverse=True):
        if _in_library(qualified, library):
            return library
    return None


def derive_network_uses(files: Files) -> tuple[list[str], list[str]]:
    """FTF-1804-F2: every name the scanned code uses from a network-capable library, by any
    import spelling, that no rule covers -- not a transport, not in its library's closed list's
    complement, not excluded with a reason -- and every scoped exclusion no use still needs."""
    resolve = _resolver(files)
    unruled: set[str] = set()
    used_scoped: set[tuple[str, str]] = set()

    def judge(me: str, qualified: str | None, statement: bool = False) -> None:
        library = _library_of(qualified) if qualified else None
        if qualified is None or library is None or resolve(qualified) is not None:
            return
        if library in CLOSED_NETWORK_NAMES:
            if qualified.rsplit(".", 1)[-1] not in CLOSED_NETWORK_NAMES[library][0]:
                return
        elif any(_in_library(qualified, n) for n in NON_NETWORK):
            return
        elif (me, qualified) in SCOPED_NON_NETWORK:
            # The import statement alone does not keep a scoped exclusion alive: only a use does.
            if not statement:
                used_scoped.add((me, qualified))
            return
        unruled.add(f"{me}: {qualified} ({library})")

    for rel, tree in _trees(files).items():
        me = module_name(rel)
        names, modules = _import_maps(tree)
        parents = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for node in ast.walk(tree):
            # A `from <library> import X` is judged as a use of X itself, so a name imported
            # only to be re-exported (or never called here) still needs its rule.
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for a in node.names:
                    if a.name != "*":
                        judge(me, f"{node.module}.{a.name}", statement=True)
                    elif _library_of(node.module):
                        unruled.add(f"{me}: {node.module}.* ({_library_of(node.module)})")
                continue
            # Only the whole dotted chain counts: `psycopg.sql.SQL`, not its `psycopg` part.
            if not isinstance(node, ast.Name | ast.Attribute) or isinstance(
                parents.get(node), ast.Attribute
            ):
                continue
            judge(me, _qualified(node, names, modules))
        # A module imported by a literal name: its uses cannot be followed, so the import
        # itself is judged as a use of the module (FTF-1804-F2-F1).
        for module in _literal_imports(tree, names, modules):
            judge(me, module)
    stale = sorted(f"{m}: {n}" for m, n in set(SCOPED_NON_NETWORK) - used_scoped)
    return sorted(unruled), stale


def _module_rule(module: str) -> str | None:
    """The table a module's rule comes from: its most specific dotted prefix wins."""
    tables = (
        ("network library", dict.fromkeys(NETWORK_LIBRARIES, "")),
        ("local module", LOCAL_MODULES),
        ("runtime library", RUNTIME_LIBRARIES),
    )
    best: tuple[int, str] | None = None
    for kind, table in tables:
        for name in table:
            if _in_library(module, name) and (best is None or len(name) > best[0]):
                best = (len(name), kind)
    return None if best is None else best[1]


def derive_unclassified_imports(files: Files) -> list[str]:
    """FTF-1804-F2 (review r1): every module the scanned code imports, other than its own
    first-party packages, has a rule -- network library, local module or runtime library."""
    # First-party: a scanned module's package, or a directory of this repository (evals/...).
    first_party = {module_name(rel).split(".")[0] for rel in files} | {"app"}
    first_party |= {p.name for p in ROOT.iterdir() if p.is_dir() and not p.name.startswith(".")}
    out: set[str] = set()
    for rel, tree in _trees(files).items():
        me = module_name(rel)
        names, modules = _import_maps(tree)
        literal = list(_literal_imports(tree, names, modules))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported = [node.module]
            else:
                continue
            for module in imported:
                if not _classified(me, module, first_party):
                    out.add(f"{me}: {module}")
        for module in literal:
            if not _classified(me, module, first_party):
                out.add(f"{me}: {module} (imported by name)")
    return sorted(out)


def _classified(me: str, module: str, first_party: set[str]) -> bool:
    if module.split(".")[0] in first_party:
        return True
    if (me, module.split(".")[0]) in SCOPED_LOCAL_MODULES:
        return True
    return _module_rule(module) is not None


def derive_stale_scoped_locals(files: Files) -> list[str]:
    """A scoped local entry whose importer no longer imports the module."""
    seen: set[tuple[str, str]] = set()
    for rel, tree in _trees(files).items():
        me = module_name(rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                seen |= {(me, a.name.split(".")[0]) for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                seen.add((me, node.module.split(".")[0]))
    return sorted(f"{m}: {n}" for m, n in set(SCOPED_LOCAL_MODULES) - seen)


def derive_unparsable(files: Files) -> list[str]:
    """FTF-1804-F2-F1: a scanned file that does not parse is RED with its path, never skipped."""
    out: list[str] = []
    for rel, text in files.items():
        try:
            ast.parse(text)
        except SyntaxError as exc:
            out.append(f"{rel}: line {exc.lineno}")
    return sorted(out)


def _literal_imports(
    tree: ast.Module, names: Mapping[str, str], modules: Mapping[str, str]
) -> Iterator[str]:
    """FTF-1804-F2-F1: `importlib.import_module("m")` (any import spelling) and
    `__import__("m")` with a literal absolute name import "m" as surely as `import m` does."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        if first.value.startswith(".") or not first.value:
            continue
        func = node.func
        target = (
            _qualified(func, names, modules) if isinstance(func, ast.Name | ast.Attribute) else None
        )
        if target == "importlib.import_module" or (
            isinstance(func, ast.Name) and func.id == "__import__" and func.id not in names
        ):
            yield first.value


def derive(files: Files) -> Derived:
    sites = derive_call_sites(files)
    unruled, stale = derive_network_uses(files)
    return Derived(
        files=files,
        call_sites=sites,
        route_groups=derive_route_groups(files),
        entry_points=derive_entry_points(files),
        reached=derive_reached(files),
        cluster_clients=derive_cluster_clients(files),
        temporal_clients=derive_temporal_clients(files),
        public_sites=derive_public_sites(files, sites),
        unruled_network_uses=unruled,
        unclassified_imports=derive_unclassified_imports(files),
        stale_scoped_locals=derive_stale_scoped_locals(files),
        unparsable=derive_unparsable(files),
        stale_exclusions=stale,
    )


def check_document(
    text: str, d: Derived, manifest_text: str, env: Mapping[str, str] | None = None
) -> list[str]:
    errors: list[str] = []

    def check(tag: str, condition: object, detail: str = "") -> None:
        if not condition:
            errors.append(f"{tag}: {detail}")

    # A merge conflict: inside the generated block --write resolves it, so say so (M16);
    # anywhere else a person resolves it (M01).
    markers = [m.start() for m in CONFLICT_MARKER.finditer(text)]
    if markers:
        markers += [m.start() for m in CONFLICT_SEPARATOR.finditer(text)]
    if markers:
        span = generated_span(text)
        inside = span is not None and all(span[0] <= at < span[1] for at in markers)
        if inside:
            return [f"M16: merge conflict markers in the generated block; {WRITE_FIX}"]
        return [
            "M01: merge conflict markers outside the generated block; resolve them by hand, "
            f"then {WRITE_FIX}"
        ]
    try:
        doc = map_block(text)
    except (ValueError, yaml.YAMLError) as exc:
        return [f"M01: {exc}"]
    check("M01", set(doc) == TOP_KEYS, f"top-level keys {sorted(set(doc) ^ TOP_KEYS)}")
    check("M01", doc.get("version") == 1, "version must be 1")
    flows: dict[str, Any] = doc.get("flows") or {}
    boundaries = security_boundaries()

    # M02 -- the deployed profile.
    boundary: pb.PrivateBoundary | None
    try:
        boundary = load_manifest(manifest_text)
    except pb.PrivacyBoundaryError:
        boundary = None
    profile = doc.get("profile") or {}
    check("M02", boundary is not None, "the committed manifest does not load")
    if boundary is not None:
        check(
            "M02",
            profile.get("manifest") == MANIFEST.relative_to(ROOT).as_posix()
            and profile.get("boundary_id") == boundary.boundary_id
            and profile.get("profile") == boundary.profile
            and profile.get("digest") == pb.boundary_digest(boundary),
            "profile block does not match the committed manifest",
        )

    # M03 -- surfaces.
    surfaces: dict[str, Any] = doc.get("surfaces") or {}
    check(
        "M03",
        list(surfaces) == list(pb.BOUNDARY_SURFACES),
        f"surfaces must be exactly {pb.BOUNDARY_SURFACES} in order",
    )
    for name in pb.BOUNDARY_SURFACES:
        s = surfaces.get(name) or {}
        check("M03", s.get("category") in CATEGORIES, f"{name}: category")
        check(
            "M03",
            s.get("effect_surface") == pb.SURFACE_TO_EFFECT_SURFACE[name],
            f"{name}: effect_surface is {pb.SURFACE_TO_EFFECT_SURFACE[name]}",
        )
        raw_refused = not pb._ACCEPTS_RAW_BODY[name]
        check(
            "M03",
            (s.get("crosses") == "telemetry_only") == raw_refused and s.get("crosses") in CROSSES,
            f"{name}: crosses must be telemetry_only exactly where the boundary refuses a raw body",
        )
        check("M03", s.get("trust_boundary") in boundaries, f"{name}: trust_boundary")
        if boundary is not None:
            check(
                "M03",
                sorted(s.get("endpoints") or []) == sorted(e.name for e in boundary.surfaces[name]),
                f"{name}: endpoints differ from the manifest",
            )

    # M04 -- flows.
    for fid, f in flows.items():
        ok = isinstance(f, Mapping)
        check("M04", ok and re.fullmatch(r"F\d\d", str(fid)), f"{fid}: id")
        if not ok:
            continue
        check(
            "M04",
            set(f) == {"category", "from", "to", "surface", "trust_boundary", "crosses", "summary"},
            f"{fid}: keys",
        )
        check("M04", f.get("category") in CATEGORIES, f"{fid}: category")
        check("M04", f.get("trust_boundary") in boundaries, f"{fid}: trust_boundary")
        check("M04", f.get("crosses") in CROSSES, f"{fid}: crosses")
        check(
            "M04",
            f.get("surface") is None or f.get("surface") in pb.BOUNDARY_SURFACES,
            f"{fid}: surface",
        )
        surface = f.get("surface")
        if surface in pb.BOUNDARY_SURFACES and isinstance(surfaces.get(surface), Mapping):
            own = surfaces[surface]
            check(
                "M04",
                (f.get("crosses"), f.get("trust_boundary"))
                == (own.get("crosses"), own.get("trust_boundary")),
                f"{fid}: crosses and trust_boundary must be its surface's",
            )
        else:
            check(
                "M04",
                f.get("crosses") != "telemetry_only",
                f"{fid}: only the telemetry surface carries telemetry_only",
            )
    for cat in CATEGORIES:
        check(
            "M04",
            any(isinstance(f, Mapping) and f.get("category") == cat for f in flows.values()),
            f"no flow in category {cat}",
        )

    # M05 -- every flow drawn exactly once; no undocumented edge.
    edges = mermaid_edges(text)
    expected = sorted(
        (str(f.get("from")), str(fid), str(f.get("to")))
        for fid, f in flows.items()
        if isinstance(f, Mapping)
    )
    check(
        "M05",
        sorted(edges) == expected,
        f"diagram edges differ: {sorted(set(edges) ^ set(expected))[:4]}",
    )

    def flow_ref(tag: str, owner: str, refs: object) -> None:
        refs_list = refs if isinstance(refs, list) else [refs]
        for r in refs_list:
            check(tag, r in flows, f"{owner}: unknown flow {r}")

    # M06 -- route groups.
    groups = doc.get("route_groups") or []
    documented_groups = {str(g.get("builder")): str(g.get("module")) for g in groups}
    check(
        "M06",
        documented_groups == d.route_groups and len(groups) == len(d.route_groups),
        f"route groups differ: {sorted(set(documented_groups.items()) ^ set(d.route_groups.items()))[:4]}",
    )
    for g in groups:
        check("M06", g.get("category") in CATEGORIES, f"{g.get('builder')}: category")
        check("M06", bool(g.get("flows")), f"{g.get('builder')}: no flow")
        flow_ref("M06", str(g.get("builder")), g.get("flows") or [])

    # M07 -- entry points.
    entries = doc.get("entry_points") or []
    documented_entries = {str(e.get("module")): list(e.get("commands") or []) for e in entries}
    check(
        "M07",
        documented_entries == d.entry_points and len(entries) == len(d.entry_points),
        f"entry points differ: {sorted(set(documented_entries) ^ set(d.entry_points))[:4]}"
        + ("" if documented_entries == d.entry_points else " (or their commands)"),
    )
    for e in entries:
        check(
            "M07",
            bool(e.get("flows")) != bool(e.get("local")),
            f"{e.get('module')}: needs flows, or `local` saying why it has none (not both)",
        )
        flow_ref("M07", str(e.get("module")), e.get("flows") or [])

    # M08 -- outbound call sites.
    sites = doc.get("call_sites") or []
    documented_sites = {(str(c.get("module")), str(c.get("symbol"))): c for c in sites}
    # FTF-H027-P3c-2: the measurement module's sites are in boundary_measurements instead.
    measured_real = {k[1]: v for k, v in d.call_sites.items() if k[0] == MEASUREMENT_MODULE}
    product_sites = {k for k in d.call_sites if k[0] != MEASUREMENT_MODULE}
    measured_doc = measurement_sites(doc)
    section = doc.get("boundary_measurements")
    check(
        "M17",
        isinstance(section, Mapping) and section.get("module") == MEASUREMENT_MODULE,
        f"boundary_measurements must name the module {MEASUREMENT_MODULE}",
    )
    check(
        "M17",
        set(measured_doc) == set(measured_real)
        and len((section or {}).get("sites") or []) == len(measured_real),
        "boundary_measurements sites differ from the code: "
        f"{sorted(set(measured_doc) ^ set(measured_real))}",
    )
    for symbol, row in measured_doc.items():
        real_site = measured_real.get(symbol)
        if real_site is None:
            continue
        check(
            "M17",
            sorted(row.get("transports") or []) == sorted(real_site.transports),
            f"boundary_measurements {symbol}: transports are {sorted(real_site.transports)}",
        )
        for hand_field in MEASUREMENT_HAND_FIELDS:
            value = row.get(hand_field)
            check(
                "M17",
                isinstance(value, str) and len(value.strip()) >= 10,
                f"boundary_measurements {symbol}: says `{hand_field}`",
            )
    missing = sorted(product_sites - set(documented_sites))
    extra = sorted(set(documented_sites) - product_sites)
    check("M08", not missing, f"call sites in code missing from the map: {missing[:4]}")
    check("M08", not extra, f"call sites in the map that do not exist: {extra[:4]}")
    check("M08", len(sites) == len(documented_sites), "a call site is listed twice")
    for key, c in documented_sites.items():
        real = d.call_sites.get(key)
        if real is None:
            continue
        label = f"{key[0]}::{key[1]}"
        check(
            "M08",
            sorted(c.get("transports") or []) == sorted(real.transports),
            f"{label}: transports",
        )
        route = derive_route(key[0], real.transports)
        check("M08", c.get("route") == route, f"{label}: route is {route}")
        wiring = "live" if key[0] in d.reached else "library-only"
        check("M08", c.get("wiring") == wiring, f"{label}: wiring is {wiring}")
        flow = c.get("flow")
        if route == "transport":
            check("M08", flow is None, f"{label}: a transport implementation has no flow")
            continue
        check("M08", bool(flow), f"{label}: no flow")
        flow_ref("M08", label, flow)
        own = [flows.get(str(x)) for x in (flow if isinstance(flow, list) else [flow])]
        on = {str(x.get("surface")) for x in own if isinstance(x, Mapping)}
        if real.surfaces:
            check(
                "M08",
                c.get("surface") in real.surfaces and len(real.surfaces) == 1,
                f"{label}: the code names surface {sorted(real.surfaces)}",
            )
        if route in ("boundary", "boundary_or_guard"):
            check("M08", c.get("surface") in pb.BOUNDARY_SURFACES, f"{label}: surface")
            check(
                "M08",
                on == {str(c.get("surface"))},
                f"{label}: its flows are on surfaces {sorted(on)}",
            )
        else:
            check("M08", c.get("surface") is None, f"{label}: an unbounded site names no surface")
        if route == "raw":
            want = loopback_statement(real.loopback_gaps)
            check(
                "M08",
                c.get("loopback_proof") == want,
                f"{label}: loopback_proof must be {want!r}",
            )
        else:
            check(
                "M08", "loopback_proof" not in c, f"{label}: only a raw site has a loopback proof"
            )
        if route in UNBOUNDED_ROUTES and (route != "raw" or real.loopback_gaps):
            check(
                "M08",
                isinstance(c.get("follow_up"), str) and bool(c.get("follow_up")),
                f"{label}: an unbounded site names its follow-up",
            )

    # M13 -- a site whose code defaults to a public host leaves the deployment (TB5), and a
    # surface-less flow says TB5 only when such a site feeds it.
    tb5_fed: set[str] = set()
    for key in d.public_sites:
        c = documented_sites.get(key)
        if c is None:
            continue
        for fid in c.get("flow") if isinstance(c.get("flow"), list) else [c.get("flow")]:
            f = flows.get(str(fid))
            tb5_fed.add(str(fid))
            check(
                "M13",
                isinstance(f, Mapping) and f.get("trust_boundary") == OUTSIDE_DEPLOYMENT,
                f"{key[0]}::{key[1]} defaults to a public host; flow {fid} must be {OUTSIDE_DEPLOYMENT}",
            )
    for fid, f in flows.items():
        if (
            isinstance(f, Mapping)
            and f.get("surface") is None
            and f.get("trust_boundary") == OUTSIDE_DEPLOYMENT
        ):
            check(
                "M13",
                str(fid) in tb5_fed,
                f"{fid}: {OUTSIDE_DEPLOYMENT} with no site that defaults to a public host",
            )

    # M09 -- cluster and Temporal clients.
    clusters = {str(c.get("module")): c for c in doc.get("cluster_clients") or []}
    check(
        "M09",
        set(clusters) == d.cluster_clients,
        f"cluster clients differ: {sorted(set(clusters) ^ d.cluster_clients)}",
    )
    for mod, c in clusters.items():
        if c.get("flow") is not None:
            flow_ref("M09", mod, c.get("flow"))
    temporal = set(doc.get("temporal_clients") or [])
    check(
        "M09",
        temporal == d.temporal_clients,
        f"temporal clients differ: {sorted(temporal ^ d.temporal_clients)}",
    )

    # M10 -- the route settings exist in the code.
    joined = "\n".join(d.files.values())
    for setting in ROUTE_SETTINGS:
        check("M10", f'"{setting}"' in joined, f"{setting} is not read by the code")

    # M11 -- the strict-privacy statement equals the computed one.
    sp = doc.get("strict_privacy") or {}
    computed = strict_privacy_blockers(
        doc, manifest_text, Inventory(d.call_sites), env if env is not None else DEPLOYED_ENV
    )
    check(
        "M11",
        list(sp.get("blockers") or []) == computed,
        f"blockers differ: {sorted(set(sp.get('blockers') or []) ^ set(computed))[:4]}",
    )
    verdict = "holds" if not computed else "blocked"
    check("M11", sp.get("verdict") == verdict, f"verdict is {verdict}")
    check("M11", sp.get("count") == len(computed), f"count is {len(computed)}")
    stated = re.findall(r"^Strict privacy claim: \*\*(HOLDS|BLOCKED)\*\*", text, re.M)
    check(
        "M11",
        stated == [verdict.upper()],
        f"the page must state 'Strict privacy claim: **{verdict.upper()}**' once",
    )

    # M16 -- the generated block is exactly what --write writes, and no hand field is UNSET
    # (FTF-1804-F3).
    span = generated_span(text)
    fix = WRITE_FIX
    if span is None:
        check("M16", False, f"the generated block markers are missing or repeated; {fix}")
    else:
        try:
            rendered: str | None = render_generated(text, d, manifest_text, env)
            why = ""
        except (ValueError, yaml.YAMLError) as exc:
            rendered, why = None, f" ({exc})"
        block = text[span[0] : span[1]]
        if rendered is not None and block != rendered:
            have_lines, want_lines = block.splitlines(), rendered.splitlines()
            first = next(
                (i for i, (a, b) in enumerate(zip(have_lines, want_lines, strict=False)) if a != b),
                min(len(have_lines), len(want_lines)),
            )
            why = f" (first difference at block line {first + 1})"
        check(
            "M16",
            rendered is not None and block == rendered,
            f"the generated block is not what the code gives{why}; {fix}",
        )
        unset = [ln.strip()[:90] for ln in block.splitlines() if UNSET in ln]
        check("M16", not unset, f"hand fields still {UNSET}; fill them in: {unset[:3]}")

    # M15 -- the scan fails closed on network-capable libraries (FTF-1804-F2).
    check(
        "M15",
        not d.unruled_network_uses,
        "network-library names with no rule (add a transport, or an exclusion that says why "
        f"it opens nothing): {d.unruled_network_uses[:4]}",
    )
    check(
        "M15",
        not d.unclassified_imports,
        "imported modules with no rule (classify each in NETWORK_LIBRARIES, LOCAL_MODULES or "
        f"RUNTIME_LIBRARIES, with the reason): {d.unclassified_imports[:4]}",
    )
    check(
        "M15",
        not d.unparsable,
        f"scanned files that do not parse (the scan cannot see them): {d.unparsable[:4]}",
    )
    check(
        "M15",
        not d.stale_scoped_locals,
        f"scoped local entries no importer needs any more: {d.stale_scoped_locals[:4]}",
    )
    check(
        "M15", not d.stale_exclusions, f"exclusions no use needs any more: {d.stale_exclusions[:4]}"
    )
    reasons = [*NON_NETWORK.values(), *SCOPED_NON_NETWORK.values()]
    reasons += [*LOCAL_MODULES.values(), *RUNTIME_LIBRARIES.values()]
    reasons += [*SCOPED_LOCAL_MODULES.values()]
    reasons += [r for _, r in CLOSED_NETWORK_NAMES.values()]
    check(
        "M15", all(isinstance(r, str) and r.strip() for r in reasons), "an exclusion with no reason"
    )

    # M12 -- no absolute claim.
    check("M12", not _ABSOLUTE.search(text), "an absolute no-leak claim")

    # M14 -- the sites refused under an enforced boundary are printed as their own class.
    refused_sites = sorted(
        f"{k[0]}::{k[1]}"
        for k, v in d.call_sites.items()
        if derive_route(k[0], v.transports) == "refused_when_enforced"
    )
    section = ""
    if REFUSED_SECTION in text:
        section = text.split(REFUSED_SECTION, 1)[1].split("\n#", 1)[0]
    listed = sorted(re.findall(r"`([\w.]+::\w+)`", section))
    check(
        "M14",
        listed == refused_sites,
        f"'{REFUSED_SECTION}' must list exactly {refused_sites}, lists {listed}",
    )
    return errors


# -- the generated block (FTF-1804-F3) ----------------------------------------------------------
#
# The rows the code decides (route groups, entry points and their sub-commands, call sites,
# cluster and Temporal clients, the strict-privacy statement) are written by
# `python3 tests/documentation/test_ftf_1804.py --write` between these two lines of the map, one
# row per line in a stable sorted order, so two changes that each add a row touch different
# lines. A row's hand-written fields (HAND_FIELDS) are kept from the page; a new row gets UNSET,
# which stays RED (M16) until a person fills it in. A merge conflict inside the block is resolved
# by re-running --write: it drops the conflict markers and keeps both sides' rows.

GEN_BEGIN = (
    "# BEGIN GENERATED ftf-1804 -- rows are written by "
    "`python3 tests/documentation/test_ftf_1804.py --write` (re-run it to resolve a merge conflict "
    "here); edit only the hand fields: category, flows, local, flow, surface, follow_up, note"
)
GEN_END = "# END GENERATED ftf-1804"
UNSET = "UNSET"
WRITE_FIX = (
    "run `python3 tests/documentation/test_ftf_1804.py --write` "
    "(it also resolves a merge conflict in the block)"
)
# A conflict's own markers; a bare `=======` counts only beside one of them, since alone it is
# a setext heading underline.
CONFLICT_MARKER = re.compile(r"^(?:<{7}|\|{7}|>{7})(?: |$)", re.M)
CONFLICT_SEPARATOR = re.compile(r"^={7}$", re.M)
GEN_SECTIONS = ("route_groups", "entry_points", "call_sites", "cluster_clients")
HAND_FIELDS: Mapping[str, tuple[str, ...]] = {
    "route_groups": ("category", "flows"),
    "entry_points": ("flows", "local"),
    "call_sites": ("surface", "flow", "follow_up"),
    "cluster_clients": ("flow", "note"),
}
_PLAIN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:\-/()]*(?: [A-Za-z0-9_.\-/()]+)*")


def _row_key(section: str, row: Mapping[str, Any]) -> object:
    if section == "route_groups":
        return str(row.get("builder"))
    if section == "call_sites":
        return (str(row.get("module")), str(row.get("symbol")))
    return str(row.get("module"))


def _yaml_value(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, list):
        return "[" + ", ".join(_yaml_value(v) for v in value) + "]"
    text = str(value)
    if _PLAIN.fullmatch(text) and ": " not in text and yaml.safe_load(text) == text:
        return text
    return json.dumps(text, ensure_ascii=False)


def _row_line(row: Mapping[str, Any]) -> str:
    return "  - {" + ", ".join(f"{k}: {_yaml_value(v)}" for k, v in row.items()) + "}"


def generated_span(text: str) -> tuple[int, int] | None:
    """(start, end) offsets of the generated block, markers included, or None."""
    start = text.find(GEN_BEGIN)
    end = text.find(GEN_END)
    if start < 0 or end < start or text.count(GEN_BEGIN) != 1 or text.count(GEN_END) != 1:
        return None
    return start, end + len(GEN_END)


def page_rows(text: str) -> dict[str, dict[object, dict[str, Any]]]:
    """The block's rows by section and key, read line by line: only section headers and rows
    are read, so a merge conflict's marker lines fall away and both sides' rows are kept (only
    their hand fields are used; which rows exist comes from the code). A key whose rows
    disagree is an error to resolve by hand."""
    span = generated_span(text)
    if span is None:
        raise ValueError("the generated block markers are missing or repeated")
    rows: dict[str, dict[object, dict[str, Any]]] = {s: {} for s in GEN_SECTIONS}
    section = ""
    for line in text[span[0] : span[1]].splitlines():
        header = re.match(r"^(\w+):", line)
        if header:
            section = header.group(1)
            continue
        if section in rows and line.startswith("  - {"):
            row = yaml.safe_load(line[4:])
            key = _row_key(section, row)
            if key in rows[section] and rows[section][key] != row:
                raise ValueError(f"{section} {key}: two different rows; keep one by hand")
            rows[section][key] = row
    return rows


def render_generated(
    text: str, d: Derived, manifest_text: str, env: Mapping[str, str] | None = None
) -> str:
    page = page_rows(text)

    def hand(section: str, key: object, name: str, default: object = UNSET) -> object:
        row = page[section].get(key)
        return row[name] if row is not None and name in row else default

    lines = [GEN_BEGIN, "route_groups:"]
    for builder in sorted(d.route_groups):
        lines.append(
            _row_line(
                {
                    "builder": builder,
                    "module": d.route_groups[builder],
                    "category": hand("route_groups", builder, "category"),
                    "flows": hand("route_groups", builder, "flows", [UNSET]),
                }
            )
        )
    lines.append("entry_points:")
    for module in sorted(d.entry_points):
        row: dict[str, Any] = {"module": module, "commands": d.entry_points[module]}
        local = hand("entry_points", module, "local", None)
        if local is not None:
            row["local"] = local
        else:
            row["flows"] = hand("entry_points", module, "flows", [UNSET])
        lines.append(_row_line(row))
    lines.append("call_sites:")
    for module, symbol in sorted(d.call_sites):
        if module == MEASUREMENT_MODULE:
            continue  # listed in the page's boundary_measurements section (hand-written)
        real = d.call_sites[(module, symbol)]
        route = derive_route(module, real.transports)
        key = (module, symbol)
        surface: object
        if route not in ("boundary", "boundary_or_guard"):
            surface = None
        elif len(real.surfaces) == 1:
            surface = next(iter(real.surfaces))
        else:
            surface = hand("call_sites", key, "surface")
        row = {
            "module": module,
            "symbol": symbol,
            "transports": sorted(real.transports),
            "route": route,
            "surface": surface,
            "flow": None if route == "transport" else hand("call_sites", key, "flow"),
            "wiring": "live" if module in d.reached else "library-only",
        }
        if route == "raw":
            row["loopback_proof"] = loopback_statement(real.loopback_gaps)
        follow_up = hand("call_sites", key, "follow_up", None)
        needs = route in UNBOUNDED_ROUTES and (route != "raw" or bool(real.loopback_gaps))
        if needs or follow_up is not None:
            row["follow_up"] = follow_up if follow_up is not None else UNSET
        lines.append(_row_line(row))
    lines.append("cluster_clients:")
    for module in sorted(d.cluster_clients):
        row = {"module": module, "flow": hand("cluster_clients", module, "flow")}
        note = hand("cluster_clients", module, "note", None)
        if note is not None:
            row["note"] = note
        lines.append(_row_line(row))
    lines.append(f"temporal_clients: {_yaml_value(sorted(d.temporal_clients))}")
    draft = "\n".join(lines) + "\n" + GEN_END
    span = generated_span(text)
    assert span is not None
    doc = map_block(text[: span[0]] + draft + "\nstrict_privacy: {}\n" + text[span[1] :])
    blockers = strict_privacy_blockers(
        doc, manifest_text, Inventory(d.call_sites), env if env is not None else DEPLOYED_ENV
    )
    lines += [
        "strict_privacy:",
        f"  verdict: {'blocked' if blockers else 'holds'}",
        f"  count: {len(blockers)}",
        "  blockers:" if blockers else "  blockers: []",
        *(f"    - {_yaml_value(b)}" for b in blockers),
        GEN_END,
    ]
    return "\n".join(lines)


def write_generated(text: str, d: Derived, manifest_text: str) -> str:
    span = generated_span(text)
    if span is None:
        raise ValueError("the generated block markers are missing or repeated")
    return text[: span[0]] + render_generated(text, d, manifest_text) + text[span[1] :]


def unnamed_inputs(named: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for root in SCAN_ROOTS:
        for p in sorted((ROOT / root).rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            if "/tests/" in f"/{rel}" or "__pycache__" in rel or rel in SOURCE_FILES:
                continue
            if not any(rel.startswith(n + "/") for n in named):
                out.append(rel)
    return out


# -- faults --------------------------------------------------------------------------------------


def _mutate(text: str, old: str, new: str, count: int = 1) -> str:
    if text.count(old) < 1:
        raise AssertionError(f"fault anchor not found: {old!r}")
    return text.replace(old, new, count)


def _code(rel: str, edit: Callable[[str], str]) -> Callable[[Files], Files]:
    def apply(files: Files) -> Files:
        out = dict(files)
        out[rel] = edit(out[rel])
        return out

    return apply


def _row_index(lines: list[str], marker: str) -> int:
    found = [i for i, line in enumerate(lines) if marker in line and line.startswith("  - {")]
    if len(found) != 1:
        raise AssertionError(f"fault anchor not found once: {marker!r}")
    return found[0]


def _swap_rows(text: str, first: str, second: str) -> str:
    lines = text.split("\n")
    a, b = _row_index(lines, first), _row_index(lines, second)
    lines[a], lines[b] = lines[b], lines[a]
    return "\n".join(lines)


def _drop_row(text: str, marker: str) -> str:
    lines = text.split("\n")
    del lines[_row_index(lines, marker)]
    return "\n".join(lines)


def _add_file(rel: str, text: str) -> Callable[[Files], Files]:
    def apply(files: Files) -> Files:
        return {**files, rel: text}

    return apply


# (name, page mutation, code mutation, manifest mutation, env, expected tag)
Fault = tuple[
    str,
    Callable[[str], str] | None,
    Callable[[Files], Files] | None,
    Callable[[str], str] | None,
    Mapping[str, str] | None,
    str,
]

NEW_SITE = (
    "from packages.security.outbound_guard import guarded_fetch\n\n\n"
    "def push(url, policy):\n    return guarded_fetch(url, policy, method='POST')\n"
)

FAULTS: list[Fault] = [
    (
        "a flow edge missing from the diagrams",
        lambda t: _mutate(t, "-->|F08| gateway", "--> gateway"),
        None,
        None,
        None,
        "M05",
    ),
    (
        "an undocumented diagram edge",
        lambda t: _mutate(
            t,
            "  api -->|F11| hf[Hugging Face]",
            "  api -->|F11| hf[Hugging Face]\n  api -->|F99| hf",
        ),
        None,
        None,
        None,
        "M05",
    ),
    (
        "a flow drawn between the wrong nodes",
        lambda t: _mutate(t, "-->|F08| gateway", "-->|F08| judge"),
        None,
        None,
        None,
        "M05",
    ),
    (
        "a flow with no trust boundary",
        lambda t: _mutate(
            t,
            'trust_boundary: TB4, crosses: content, summary: "Model calls',
            'trust_boundary: TB99, crosses: content, summary: "Model calls',
        ),
        None,
        None,
        None,
        "M04",
    ),
    (
        "a category with no flow",
        lambda t: t.replace("category: history", "category: control"),
        None,
        None,
        None,
        "M04",
    ),
    (
        "an unknown crossing",
        lambda t: _mutate(t, "crosses: telemetry_only, summary", "crosses: nothing, summary"),
        None,
        None,
        None,
        "M04",
    ),
    (
        "telemetry said to carry content",
        lambda t: _mutate(
            t,
            "  telemetry: {category: telemetry, effect_surface: history, crosses: telemetry_only",
            "  telemetry: {category: telemetry, effect_surface: history, crosses: content",
        ),
        None,
        None,
        None,
        "M03",
    ),
    (
        "a surface endpoint the manifest does not declare",
        lambda t: _mutate(
            t,
            "  judge: {category: model, effect_surface: judge, crosses: content, trust_boundary: TB4, endpoints: []}",
            "  judge: {category: model, effect_surface: judge, crosses: content, trust_boundary: TB4, endpoints: [judge-a]}",
        ),
        None,
        None,
        None,
        "M03",
    ),
    (
        "a wrong effect surface",
        lambda t: _mutate(
            t,
            "  gateway: {category: model, effect_surface: model",
            "  gateway: {category: model, effect_surface: judge",
        ),
        None,
        None,
        None,
        "M03",
    ),
    (
        "a stale manifest digest",
        lambda t: re.sub(r"digest: [0-9a-f]{64}", "digest: " + "0" * 64, t),
        None,
        None,
        None,
        "M02",
    ),
    (
        "a route group missing",
        lambda t: re.sub(r"  - \{builder: build_review_export_router[^\n]*\n", "", t),
        None,
        None,
        None,
        "M06",
    ),
    (
        "a router mounted in code and missing from the map",
        None,
        _code(
            MAIN,
            lambda s: _mutate(
                s,
                "    return app\n\n",
                "    app.include_router(build_extra_router())\n    return app\n\n",
            ),
        ),
        None,
        None,
        "M06",
    ),
    (
        "an entry-point command missing",
        lambda t: _mutate(t, "run-development-suite", "run-suite"),
        None,
        None,
        None,
        "M07",
    ),
    (
        "an entry point with neither flows nor a reason",
        lambda t: re.sub(
            r"(module: app\.services\.zero_egress_qualification, commands: \[\]), local: \"[^\"]*\"",
            r"\1",
            t,
        ),
        None,
        None,
        None,
        "M07",
    ),
    (
        "a new worker entry point",
        None,
        _add_file("workers/data/__main__.py", "import argparse\n"),
        None,
        None,
        "M07",
    ),
    (
        "a call site missing from the map",
        lambda t: re.sub(r"  - \{module: packages\.integrations\.mlflow\.client[^\n]*\n", "", t),
        None,
        None,
        None,
        "M08",
    ),
    (
        "a new outbound call site in code",
        None,
        _add_file("workers/data/exporter.py", NEW_SITE),
        None,
        None,
        "M08",
    ),
    (
        "an aliased transport import",
        None,
        _add_file(
            "workers/data/exporter.py",
            NEW_SITE.replace("import guarded_fetch", "import guarded_fetch as gf").replace(
                "return guarded_fetch(", "return gf("
            ),
        ),
        None,
        None,
        "M08",
    ),
    (
        "a lazy aliased gateway import",
        None,
        _add_file(
            "workers/data/exporter.py",
            "def push(url, policy):\n    from packages.litellm_client.gateway_transport import gateway_fetch as gw\n\n    return gw(url, policy)\n",
        ),
        None,
        None,
        "M08",
    ),
    (
        "a transport re-exported by another module",
        None,
        _add_file(
            "workers/data/exporter.py",
            "from app.datasets.source_s3 import guarded_fetch\n\n\ndef push(url, policy):\n    return guarded_fetch(url, policy)\n",
        ),
        None,
        None,
        "M08",
    ),
    (
        "a content flow relabelled telemetry",
        lambda t: _mutate(
            t,
            "from: api, to: pg, surface: null, trust_boundary: TB2, crosses: content",
            "from: api, to: pg, surface: null, trust_boundary: TB2, crosses: telemetry_only",
        ),
        None,
        None,
        None,
        "M04",
    ),
    (
        "a surface flow with another crossing",
        lambda t: _mutate(
            t,
            'surface: data, trust_boundary: TB3, crosses: content, summary: "Dataset uploads',
            'surface: data, trust_boundary: TB3, crosses: reference_only, summary: "Dataset uploads',
        ),
        None,
        None,
        None,
        "M04",
    ),
    (
        "a surface flow on another trust boundary",
        lambda t: _mutate(
            t, "surface: gateway, trust_boundary: TB4", "surface: gateway, trust_boundary: TB2"
        ),
        None,
        None,
        None,
        "M04",
    ),
    (
        "a public-host flow kept inside the deployment",
        lambda t: _mutate(
            t,
            "to: hf, surface: null, trust_boundary: TB5",
            "to: hf, surface: null, trust_boundary: TB4",
        ),
        None,
        None,
        None,
        "M13",
    ),
    (
        "an internal flow claimed to leave the deployment",
        lambda t: _mutate(
            t,
            "from: api, to: pg, surface: null, trust_boundary: TB2",
            "from: api, to: pg, surface: null, trust_boundary: TB5",
        ),
        None,
        None,
        None,
        "M13",
    ),
    ("the boundary not enforced in the deployment settings", None, None, None, {}, "M11"),
    (
        "a call site whose route is overstated",
        lambda t: _mutate(
            t,
            "symbol: _no_proxy_opener, transports: [build_opener], route: raw",
            "symbol: _no_proxy_opener, transports: [build_opener], route: boundary",
        ),
        None,
        None,
        None,
        "M08",
    ),
    (
        "a library-only site called live",
        lambda t: _mutate(
            t,
            "symbol: _judge_fetch, transports: [guarded_fetch, guarded_fetch_in_boundary], route: boundary_or_guard, surface: judge, flow: F09, wiring: library-only",
            "symbol: _judge_fetch, transports: [guarded_fetch, guarded_fetch_in_boundary], route: boundary_or_guard, surface: judge, flow: F09, wiring: live",
        ),
        None,
        None,
        None,
        "M08",
    ),
    (
        "an acquisition resolver's profile check removed in code",
        None,
        _code(
            "apps/api/app/target_connectors/github_branch_ref_resolver.py",
            lambda s: _mutate(
                s,
                "fetch = acquisition_fetch(fetch, security_profile, GitHubDestinationRefusedError, policy)",
                "pass",
            ),
        ),
        None,
        None,
        "M11",
    ),
    (
        "a refused-under-boundary site that also reaches the guard",
        None,
        _code(
            "apps/api/app/component_bindings/component_binding_crud.py",
            lambda s: _mutate(
                _mutate(
                    s,
                    "from packages.security.boundary_refusal import unless_boundary_enforced\n",
                    "from packages.security.boundary_refusal import unless_boundary_enforced\n"
                    "from packages.security.outbound_guard import guarded_fetch\n",
                ),
                "    return unless_boundary_enforced(ComponentBindingNotPermittedError)(url, policy, **kwargs)",
                "    unless_boundary_enforced(ComponentBindingNotPermittedError)\n"
                "    return guarded_fetch(url, policy, **kwargs)",
            ),
        ),
        None,
        None,
        "M11",
    ),
    (
        "a refused-under-boundary site missing from its section",
        lambda t: re.sub(
            r"`app\.component_bindings\.component_binding_crud::_unmapped_health_fetch`",
            "the vLLM probe",
            t,
            count=1,
        ),
        None,
        None,
        None,
        "M14",
    ),
    (
        "the judge routed off the boundary in code",
        None,
        _code(
            "workers/evaluation/llm_judge_grader.py",
            lambda s: _mutate(
                s,
                'guarded_fetch_in_boundary(url, policy, surface="judge", **kwargs)',
                "guarded_fetch(url, policy, **kwargs)",
            ),
        ),
        None,
        None,
        "M08",
    ),
    (
        "a boundary site on the wrong surface",
        lambda t: _mutate(
            t, "route: boundary, surface: registry", "route: boundary, surface: data"
        ),
        None,
        None,
        None,
        "M08",
    ),
    (
        "an unbounded site with no follow-up",
        lambda t: _mutate(
            t,
            "follow_up: FTF-1804-F1 (the probe follows redirects and its host is "
            "SOVRA_SERVING_BIND_HOST)",
            "follow_up: ''",
        ),
        None,
        None,
        None,
        "M08",
    ),
    (
        "a Temporal client added in code",
        None,
        _add_file("workers/data/history.py", "import temporalio.client\n"),
        None,
        None,
        "M09",
    ),
    (
        "a cluster client added in code",
        None,
        _add_file("workers/data/cluster.py", "BIN = 'kubectl'\n"),
        None,
        None,
        "M09",
    ),
    (
        "the verdict asserted instead of computed",
        lambda t: _mutate(t, "verdict: blocked", "verdict: holds"),
        None,
        None,
        None,
        "M11",
    ),
    (
        "a blocker dropped from the statement",
        lambda t: re.sub(
            r"    - outside_boundary:workers\.deploy\.adapters\.vllm_adapter\.vllm_serving_controller"
            r"::_no_proxy_opener\n",
            "",
            t,
        ),
        None,
        None,
        None,
        "M11",
    ),
    (
        "the prose verdict differs",
        lambda t: _mutate(
            t, "Strict privacy claim: **BLOCKED**", "Strict privacy claim: **HOLDS**"
        ),
        None,
        None,
        None,
        "M11",
    ),
    (
        "an external gateway in the deployment settings",
        None,
        None,
        None,
        {"SOVRA_LITELLM_GATEWAY_URL": "https://api.openai.com:443/v1"},
        "M11",
    ),
    (
        "an undeclared judge endpoint in the manifest",
        None,
        None,
        lambda m: _mutate(
            m,
            "  judge: []",
            "  judge:\n    - {name: judge-a, scheme: https, host: 10.0.0.9, port: 443, network: 10.0.0.9/32}",
        ),
        None,
        "M03",
    ),
    (
        "a public judge endpoint in the manifest",
        None,
        None,
        lambda m: _mutate(
            m,
            "  judge: []",
            "  judge:\n    - {name: judge-a, scheme: https, host: 8.8.8.8, port: 443, network: 8.8.8.8/32}",
        ),
        None,
        "M02",
    ),
    (
        "an absolute no-leak claim",
        lambda t: _mutate(t, "## 1.", "Nothing can leak. Guaranteed.\n\n## 1."),
        None,
        None,
        None,
        "M12",
    ),
    # FTF-1804-F2 -- the scan fails closed on network-capable libraries.
    (
        "a network library with no rule (httpx)",
        None,
        _add_file(
            "workers/data/http_pull.py",
            "import httpx\n\n\ndef pull(url):\n    return httpx.get(url)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "an imported module with no rule (a new third-party library)",
        None,
        _add_file(
            "workers/data/feed_pull.py",
            "import feedparser\n\n\ndef pull(url):\n    return feedparser.parse(url)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a dotted import whose root only starts with a local module's name",
        None,
        _add_file(
            "workers/data/report_pull.py",
            "import reportlab.pdfgen\n\n\ndef draw(path):\n    return reportlab.pdfgen.canvas.Canvas(path)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a tokenizer downloaded from the hub",
        None,
        _add_file(
            "workers/data/hub_tokenizer.py",
            "from tokenizers import Tokenizer\n\n\ndef load(repo):\n    return Tokenizer.from_pretrained(repo)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "an XML document builder that opens a URI",
        None,
        _add_file(
            "workers/data/xml_pull.py",
            "from xml.dom.xmlbuilder import DOMBuilder\n\n\ndef pull(uri):\n"
            "    return DOMBuilder().parseURI(uri)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a minidom DOM implementation that opens a URI",
        None,
        _add_file(
            "workers/data/minidom_pull.py",
            "from xml.dom.minidom import getDOMImplementation\n\n\ndef pull(uri):\n"
            "    impl = getDOMImplementation()\n"
            "    return impl.createDOMBuilder(impl.MODE_SYNCHRONOUS, None).parseURI(uri)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a torch distributed rendezvous",
        None,
        _add_file(
            "workers/training/rendezvous.py",
            "import torch.distributed\n\n\ndef join(url):\n"
            '    torch.distributed.init_process_group("gloo", init_method=url)\n',
        ),
        None,
        None,
        "M15",
    ),
    # FTF-1804-F2-F1 (certifier r1): from-imports, literal imports by name, parse failures,
    # and ctypes scoped to its reviewed importers.
    (
        "an unclassified module reached only by a from-import",
        None,
        _add_file(
            "workers/data/curl_pull.py",
            "from pycurl import Curl\n\n\ndef handle():\n    return Curl()\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "an unclassified module reached only by a dotted from-import",
        None,
        _add_file(
            "workers/data/feed_api.py",
            "from feedparser.api import parse\n\n\ndef pull(url):\n    return parse(url)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a network library imported by a literal name (importlib.import_module)",
        None,
        _add_file(
            "workers/data/dyn_requests.py",
            "import importlib\n\n\ndef pull(url):\n"
            '    return importlib.import_module("requests").get(url)\n',
        ),
        None,
        None,
        "M15",
    ),
    (
        "a network library imported by a literal name (from importlib import import_module)",
        None,
        _add_file(
            "workers/data/dyn_urllib.py",
            "from importlib import import_module\n\n\ndef pull(url):\n"
            '    return import_module("urllib.request").urlopen(url)\n',
        ),
        None,
        None,
        "M15",
    ),
    (
        "a network library imported by a literal name (__import__)",
        None,
        _add_file(
            "workers/data/dyn_socket.py",
            'def dial(host):\n    return __import__("socket").create_connection((host, 80))\n',
        ),
        None,
        None,
        "M15",
    ),
    (
        "an unclassified module imported by a literal name",
        None,
        _add_file(
            "workers/data/dyn_feed.py",
            "import importlib\n\n\ndef pull(url):\n"
            '    return importlib.import_module("feedparser").parse(url)\n',
        ),
        None,
        None,
        "M15",
    ),
    (
        "a scanned file that does not parse",
        None,
        _add_file("workers/data/broken.py", "def pull(:\n    return None\n"),
        None,
        None,
        "M15",
    ),
    (
        "ctypes in a module its scoped entry does not name",
        None,
        _add_file(
            "workers/data/libc_call.py",
            "import ctypes\n\n\ndef libc():\n    return ctypes.CDLL(None)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a scoped ctypes entry its importer no longer needs",
        None,
        _code(
            "workers/training/adapters/axolotl_adapter/trainer_guard.py",
            lambda x: _mutate(x, "import ctypes\n", "\n"),
        ),
        None,
        None,
        "M15",
    ),
    (
        "an imported stdlib module with no rule",
        None,
        _add_file(
            "workers/data/mail_pull.py",
            "import mailbox\n\n\ndef pull(path):\n    return mailbox.mbox(path)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a network-library name imported and re-exported, never called here",
        None,
        _add_file(
            "workers/data/net_reexport.py",
            'from httpx import get as fetch\n\n__all__ = ["fetch"]\n',
        ),
        None,
        None,
        "M15",
    ),
    (
        "a star import from a network library",
        None,
        _add_file("workers/data/net_star.py", "from socket import *  # noqa: F403\n"),
        None,
        None,
        "M15",
    ),
    (
        "a closed-list engine factory imported from its defining module",
        None,
        _add_file(
            "workers/data/deep_engine.py",
            "from sqlalchemy.engine.create import create_engine\n\n\n"
            "def engine(url):\n    return create_engine(url)\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a raw socket in a module its scoped exclusion does not name",
        None,
        _add_file(
            "workers/data/raw_socket.py",
            "import socket\n\n\ndef dial(host):\n    return socket.socket().connect((host, 80))\n",
        ),
        None,
        None,
        "M15",
    ),
    (
        "a scoped exclusion no use needs any more",
        None,
        _code(
            "apps/api/app/config/docker_local_stack.py",
            lambda x: _mutate(
                x,
                'ThreadingHTTPServer(("0.0.0.0", port), _make_handler(config))',
                "_make_handler(config)",
            ),
        ),
        None,
        None,
        "M15",
    ),
    (
        "psycopg.connect used by a new module",
        None,
        _add_file(
            "workers/data/pg_pull.py",
            "import psycopg\n\n\ndef pull(dsn):\n    return psycopg.connect(dsn)\n",
        ),
        None,
        None,
        "M08",
    ),
    (
        "a stored psycopg.connect default in a new module (a reference, not a call)",
        None,
        _add_file(
            "workers/data/pg_default.py",
            "from psycopg import connect as _c\n\n\ndef pull(dsn, connect=_c):\n    return connect(dsn)\n",
        ),
        None,
        None,
        "M08",
    ),
    (
        "an asyncio event-loop connection in a new module",
        None,
        _add_file(
            "workers/data/loop_pull.py",
            "import asyncio\n\n\nasync def pull(host):\n    loop = asyncio.get_running_loop()\n    return await loop.create_connection(asyncio.Protocol, host, 80)\n",
        ),
        None,
        None,
        "M08",
    ),
    (
        "an asyncio stream connection in a new module",
        None,
        _add_file(
            "workers/data/stream_pull.py",
            "import asyncio\n\n\nasync def pull(host):\n    return await asyncio.open_connection(host, 80)\n",
        ),
        None,
        None,
        "M08",
    ),
    (
        "a SQLAlchemy async engine in a new module",
        None,
        _add_file(
            "workers/data/async_db.py",
            "from sqlalchemy.ext.asyncio import create_async_engine\n\n\ndef engine(url):\n    return create_async_engine(url)\n",
        ),
        None,
        None,
        "M08",
    ),
    # FTF-1804-F3 -- the generated block is what --write writes.
    (
        "a derived field of a generated row edited by hand",
        lambda t: _mutate(
            t,
            "symbol: resolve_and_validate, transports: [getaddrinfo]",
            "symbol: resolve_and_validate, transports: [getaddrinfo, urlopen]",
        ),
        None,
        None,
        None,
        "M16",
    ),
    (
        "generated rows out of order",
        lambda t: _swap_rows(
            t,
            "symbol: resolve_and_verify_huggingface_artifact,",
            "symbol: resolve_huggingface_snapshot,",
        ),
        None,
        None,
        None,
        "M16",
    ),
    (
        "a generated row deleted",
        lambda t: _drop_row(t, "symbol: resolve_and_validate, transports: [getaddrinfo]"),
        None,
        None,
        None,
        "M16",
    ),
    (
        "a hand field left UNSET",
        lambda t: _mutate(
            t,
            "symbol: connect_source, transports: [psycopg.connect], route: raw, surface: null, flow: F05",
            "symbol: connect_source, transports: [psycopg.connect], route: raw, surface: null, flow: UNSET",
        ),
        None,
        None,
        None,
        "M16",
    ),
    (
        "the generated block stale against the code (a new sub-command)",
        None,
        _code(
            "apps/api/app/auth/membership_admin_cli.py",
            lambda x: _mutate(
                x,
                'grant = sub.add_parser("grant")',
                'sub.add_parser("audit")\n    grant = sub.add_parser("grant")',
            ),
        ),
        None,
        None,
        "M16",
    ),
    (
        "the generated block's end marker removed",
        lambda t: _mutate(t, GEN_END, "# end"),
        None,
        None,
        None,
        "M16",
    ),
    (
        "the blocker count edited",
        lambda t: re.sub(r"^  count: \d+$", "  count: 0", t, count=1, flags=re.M),
        None,
        None,
        None,
        "M11",
    ),
]


def bounded_only(sites: dict[tuple[str, str], CallSite]) -> Inventory:
    return Inventory(
        {k: v for k, v in sites.items() if derive_route(k[0], v.transports) not in UNBOUNDED_ROUTES}
    )


def strict_rule_shown_both_ways(doc: Mapping[str, Any], manifest: str, d: Derived) -> list[str]:
    """On a configuration where every call site goes through the boundary the rule finds no
    blocker; an external judge or provider route, an undocumented route or content path, or a
    relaxed profile each makes it RED."""
    out: list[str] = []
    clean_doc = dict(doc)
    clean_doc["call_sites"] = [
        c for c in doc["call_sites"] if c.get("route") not in UNBOUNDED_ROUTES
    ]
    clean_doc["flows"] = {
        k: v for k, v in doc["flows"].items() if v.get("trust_boundary") != OUTSIDE_DEPLOYMENT
    }
    inv = bounded_only(d.call_sites)
    base = strict_privacy_blockers(clean_doc, manifest, inv, DEPLOYED_ENV)
    print(f"{'ok  ' if not base else 'FAIL'} all-bounded configuration: claim holds ({base[:2]})")
    if base:
        out.append("all-bounded configuration still blocked")
    judge_flow = dict(clean_doc["flows"])
    judge_flow["F09"] = {**judge_flow["F09"], "trust_boundary": OUTSIDE_DEPLOYMENT}
    cases: list[tuple[str, Mapping[str, Any], str, Inventory, Mapping[str, str], str]] = [
        (
            "external judge route documented as leaving the deployment",
            {**clean_doc, "flows": judge_flow},
            manifest,
            inv,
            {},
            "content_leaves_deployment:F09",
        ),
        (
            "external provider gateway in the settings",
            clean_doc,
            manifest,
            inv,
            {"SOVRA_LITELLM_GATEWAY_URL": "https://api.anthropic.com:443"},
            "external_route:SOVRA_LITELLM_GATEWAY_URL",
        ),
        (
            "external identity provider in the settings",
            clean_doc,
            manifest,
            inv,
            {"SOVRA_OIDC_TOKEN_ENDPOINT": "https://login.example.com:443/token"},
            "external_route:SOVRA_OIDC_TOKEN_ENDPOINT",
        ),
        (
            "database outside the boundary",
            clean_doc,
            manifest,
            inv,
            {"SOVRA_DATABASE_URL": "postgresql+psycopg://u@db.example.com:5432/x"},
            "external_route:SOVRA_DATABASE_URL",
        ),
        (
            "undeclared judge endpoint",
            clean_doc,
            manifest.replace(
                "  judge: []",
                "  judge:\n    - {name: judge-a, scheme: https, host: 10.0.0.9, port: 443, network: 10.0.0.9/32}",
            ),
            inv,
            {},
            "undocumented_route:judge/judge-a",
        ),
        (
            "public judge endpoint",
            clean_doc,
            manifest.replace(
                "  judge: []",
                "  judge:\n    - {name: judge-a, scheme: https, host: 8.8.8.8, port: 443, network: 8.8.8.8/32}",
            ),
            inv,
            {},
            "manifest_invalid",
        ),
        (
            "relaxed profile",
            clean_doc,
            manifest.replace("profile: zero_egress", "profile: standard"),
            inv,
            {},
            "profile_not_strict:standard",
        ),
        (
            "undocumented content path",
            clean_doc,
            manifest,
            Inventory(
                {**inv.call_sites, ("workers.data.exporter", "push"): CallSite({"guarded_fetch"})}
            ),
            {},
            "undocumented_call_site:workers.data.exporter::push",
        ),
        (
            "the measured resolver query in another function of the collector",
            doc,
            manifest,
            Inventory(
                {
                    **d.call_sites,
                    (MEASUREMENT_MODULE, "_other"): CallSite({"getaddrinfo"}, set(), [GAP_HOST]),
                }
            ),
            {},
            f"outside_boundary:{MEASUREMENT_MODULE}::_other",
        ),
        (
            "a resolver query anywhere else",
            doc,
            manifest,
            Inventory(
                {
                    **d.call_sites,
                    ("workers.data.resolve", "_lookup"): CallSite(
                        {"getaddrinfo"}, set(), [GAP_HOST]
                    ),
                }
            ),
            {},
            "outside_boundary:workers.data.resolve::_lookup",
        ),
        (
            "the collector's lookup site doing more than the resolver query",
            doc,
            manifest,
            Inventory(
                {
                    **d.call_sites,
                    MEASUREMENT_LOOKUP: CallSite({"getaddrinfo", "urlopen"}, set(), [GAP_HOST]),
                }
            ),
            {},
            f"outside_boundary:{MEASUREMENT_MODULE}::_lookup",
        ),
        (
            "a raw dial in the collector that is not proven loopback",
            doc,
            manifest,
            Inventory(
                {
                    **d.call_sites,
                    (MEASUREMENT_MODULE, "_control"): CallSite(
                        {"create_connection"}, set(), [GAP_HOST]
                    ),
                }
            ),
            {},
            f"outside_boundary:{MEASUREMENT_MODULE}::_control",
        ),
        (
            "a collector site missing from boundary_measurements",
            {
                **doc,
                "boundary_measurements": {
                    "module": MEASUREMENT_MODULE,
                    "sites": [
                        s
                        for s in doc["boundary_measurements"]["sites"]
                        if s.get("symbol") != "_dial"
                    ],
                },
            },
            manifest,
            Inventory(dict(d.call_sites)),
            {},
            f"undocumented_call_site:{MEASUREMENT_MODULE}::_dial",
        ),
        (
            "judge call site off the boundary",
            clean_doc,
            manifest,
            Inventory(
                {
                    **inv.call_sites,
                    ("workers.evaluation.llm_judge_grader", "_judge_fetch"): CallSite(
                        {"guarded_fetch"}
                    ),
                }
            ),
            {},
            "outside_boundary:workers.evaluation.llm_judge_grader::_judge_fetch",
        ),
    ]
    for name, doc_i, man_i, inv_i, env_i, expected in cases:
        got = strict_privacy_blockers(doc_i, man_i, inv_i, {**DEPLOYED_ENV, **env_i})
        hit = expected in got
        print(f"{'ok  ' if hit else 'FAIL'} strict claim RED on {name} ({expected})")
        if not hit:
            out.append(f"{name}: got {got[:3]}")
    inside = {
        "SOVRA_DATABASE_URL": "postgresql+psycopg://u@127.0.0.1:5432/x",
        "SOVRA_UPLOAD_S3_ENDPOINT": "http://127.0.0.1:8333",
    }
    for name, source, holds in (
        (
            "a socket to a loopback literal",
            "import socket\nLOOP = '127.0.0.1'\n\n\ndef probe(port):\n    with socket.create_connection((LOOP, port), timeout=1):\n        return True\n",
            True,
        ),
        (
            "an opener with no proxy and no redirect, but a configured destination",
            "import urllib.request\n\n\nclass _NoRedirect(urllib.request.HTTPRedirectHandler):\n    def redirect_request(self, *args):\n        return None\n\n\ndef opener():\n    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)\n",
            False,
        ),
        (
            "a socket to a configured host",
            "import socket\n\n\ndef probe(host, port):\n    with socket.create_connection((host, port), timeout=1):\n        return True\n",
            False,
        ),
        (
            "urlopen of a loopback literal (environment proxy, redirects)",
            "import urllib.request\n\n\ndef probe():\n    return urllib.request.urlopen('http://127.0.0.1:8080/health')\n",
            False,
        ),
    ):
        probe_sites = derive_call_sites({"workers/data/probe_local.py": source})
        merged = Inventory({**inv.call_sites, **probe_sites})
        documented = dict(clean_doc)
        documented["call_sites"] = [
            *clean_doc["call_sites"],
            *({"module": k[0], "symbol": k[1]} for k in probe_sites),
        ]
        got = strict_privacy_blockers(documented, manifest, merged, DEPLOYED_ENV)
        ok = (
            (not got)
            if holds
            else any(g.startswith("outside_boundary:workers.data.probe_local::") for g in got)
        )
        print(
            f"{'ok  ' if ok else 'FAIL'} loopback class: {name} -> {'holds' if holds else 'blocked'} ({got[:1]})"
        )
        if not ok:
            out.append(f"loopback class: {name}: got {got[:2]}")
    unenforced = strict_privacy_blockers(clean_doc, manifest, inv, {})
    hit = unenforced == ["boundary_not_enforced"]
    print(
        f"{'ok  ' if hit else 'FAIL'} strict claim RED when the boundary is not enforced ({unenforced[:2]})"
    )
    if not hit:
        out.append(f"boundary not enforced: got {unenforced[:3]}")
    got = strict_privacy_blockers(clean_doc, manifest, inv, {**DEPLOYED_ENV, **inside})
    print(
        f"{'ok  ' if not got else 'FAIL'} declared database and object store keep the claim ({got[:2]})"
    )
    if got:
        out.append("declared endpoints blocked the claim")
    return out


def generated_block_shown_both_ways(text: str, d: Derived, manifest: str) -> list[str]:
    """FTF-1804-F2/F3 cases the fault table cannot express: --write resolves a merge conflict
    inside the block, refuses one whose two sides disagree on a row, an edit outside the block
    leaves the block GREEN, and an exclusion with no reason is RED."""
    out: list[str] = []
    lines = text.split("\n")
    i = _row_index(lines, "symbol: resolve_and_validate, transports: [getaddrinfo]")
    row = lines[i]
    conflicted = "\n".join(
        [*lines[:i], "<<<<<<< ours", row, "=======", row, ">>>>>>> theirs", *lines[i + 1 :]]
    )
    try:
        healed = write_generated(conflicted, d, manifest)
    except ValueError as exc:
        healed = f"refused: {exc}"
    ok = healed == text
    print(
        f"{'ok  ' if ok else 'FAIL'} --write resolves a merge conflict inside the generated block"
    )
    if not ok:
        out.append("--write did not resolve a conflict inside the block")
    # The conflicted page itself is RED with the --write instruction (M16), and a conflict
    # outside the block is RED with the resolve-by-hand instruction (M01).
    told = check_document(conflicted, d, manifest)
    said = told == [f"M16: merge conflict markers in the generated block; {WRITE_FIX}"]
    print(f"{'ok  ' if said else 'FAIL'} a conflict inside the block is RED (M16) naming --write")
    if not said:
        out.append(f"a conflict inside the block did not name --write: {told[:2]}")
    j = next(n for n, line in enumerate(lines) if line.startswith("| `identity_only`"))
    prose = "\n".join(
        [
            *lines[:j],
            "<<<<<<< ours",
            lines[j],
            "=======",
            lines[j],
            ">>>>>>> theirs",
            *lines[j + 1 :],
        ]
    )
    told = check_document(prose, d, manifest)
    said = len(told) == 1 and told[0].startswith("M01: merge conflict markers outside")
    # A partly resolved conflict (its opening marker deleted) is still one; a lone setext
    # underline is not.
    for leftover in ([">>>>>>> theirs"], ["|||||||", "=======", lines[j]]):
        half = "\n".join([*lines[: j + 1], *leftover, *lines[j + 1 :]])
        got = check_document(half, d, manifest)
        ok_half = len(got) == 1 and got[0].startswith("M01: merge conflict markers outside")
        print(
            f"{'ok  ' if ok_half else 'FAIL'} leftover markers {leftover[:2]} with no opening marker are RED (M01)"
        )
        if not ok_half:
            out.append(f"leftover conflict markers {leftover[:2]} were not M01: {got[:2]}")
    setext = "\n".join([*lines[: j + 1], "", "Heading", "=======", *lines[j + 1 :]])
    got = check_document(setext, d, manifest)
    print(
        f"{'ok  ' if not got else 'FAIL'} a setext heading underline is not a conflict ({got[:1]})"
    )
    if got:
        out.append(f"a setext underline was read as a conflict: {got[:2]}")
    print(
        f"{'ok  ' if said else 'FAIL'} a conflict outside the block is RED (M01) to resolve by hand"
    )
    if not said:
        out.append(f"a conflict outside the block was not M01: {told[:2]}")
    other = row.replace("flow: null", "flow: F05")
    disagreeing = "\n".join(
        [*lines[:i], "<<<<<<< ours", row, "=======", other, ">>>>>>> theirs", *lines[i + 1 :]]
    )
    try:
        write_generated(disagreeing, d, manifest)
        refused = False
    except ValueError:
        refused = True
    print(
        f"{'ok  ' if refused else 'FAIL'} --write refuses a conflict whose sides disagree on a row"
    )
    if not refused:
        out.append("--write merged two disagreeing rows")
    outside = _mutate(
        text, "OIDC token, refresh and key-set calls", "OIDC token, refresh and JWKS calls"
    )
    green = not check_document(outside, d, manifest)
    print(f"{'ok  ' if green else 'FAIL'} an edit outside the generated block leaves it GREEN")
    if not green:
        out.append("an edit outside the block turned it RED")
    global NON_NETWORK
    saved = NON_NETWORK
    NON_NETWORK = {**saved, "ssl.SSLError": " "}
    try:
        red = any(
            e.startswith("M15:") and "no reason" in e for e in check_document(text, d, manifest)
        )
    finally:
        NON_NETWORK = saved
    print(
        f"{'ok  ' if red else 'FAIL'} fault 'an exclusion with no reason' -> {'RED (M15)' if red else 'not detected'}"
    )
    if not red:
        out.append("an exclusion with no reason was not detected")
    return out


def main() -> int:
    text = DOC.read_text(encoding="utf-8")
    manifest = MANIFEST.read_text(encoding="utf-8")
    files = repository_files()
    d = derive(files)
    if "--write" in sys.argv[1:]:
        text = write_generated(text, d, manifest)
        DOC.write_text(text, encoding="utf-8")
        print(f"wrote the generated block of {DOC.relative_to(ROOT)}")

    unnamed = unnamed_inputs(SOURCE_DIRS)
    print(f"{'ok  ' if not unnamed else 'FAIL'} every source directory is named ({unnamed[:3]})")
    if unnamed:
        return 1
    dropped = unnamed_inputs(tuple(x for x in SOURCE_DIRS if x != "workers/evaluation"))
    hit = any(r.startswith("workers/evaluation/") for r in dropped)
    print(
        f"{'ok  ' if hit else 'FAIL'} fault 'source directory not named' -> {'RED' if hit else 'not detected'}"
    )
    if not hit:
        return 1

    errors = check_document(text, d, manifest)
    if errors:
        print("FAIL the page does not match the code:")
        for e in errors:
            print(f"  {e}")
        return 1
    doc = map_block(text)
    print(
        f"ok   map true to code: {len(doc['surfaces'])} surfaces, {len(doc['flows'])} flows, "
        f"{len(doc['route_groups'])} route groups, {len(doc['entry_points'])} entry points, "
        f"{len(doc['call_sites'])} call sites; strict privacy {doc['strict_privacy']['verdict']} "
        f"({len(doc['strict_privacy']['blockers'])} blockers)"
    )

    mounted = mounted_endpoint_modules()
    group_modules = {str(g["module"]) for g in doc["route_groups"]}
    stray, empty = mounted_mismatch(group_modules, mounted)
    # Shown able to fail: a route mounted from a module no group maps (app.add_api_route,
    # app.mount or a router included through a variable all land here), and a mapped group
    # with no mounted route.
    caught = mounted_mismatch(group_modules, mounted | {"app.extra.unmapped_routes"})[0] == [
        "app.extra.unmapped_routes"
    ] and mounted_mismatch(group_modules | {"app.extra.unmounted_routes"}, mounted)[1] == [
        "app.extra.unmounted_routes"
    ]
    print(
        f"{'ok  ' if caught else 'FAIL'} fault 'a route mounted outside a mapped group' -> {'RED' if caught else 'not detected'}"
    )
    if not caught:
        return 1
    print(
        f"{'ok  ' if not stray and not empty else 'FAIL'} real app: {len(mounted)} endpoint modules, each in a mapped group (stray {stray[:2]}, empty {empty[:2]})"
    )
    if stray or empty:
        return 1

    missed = len(strict_rule_shown_both_ways(doc, manifest, d))
    missed += len(generated_block_shown_both_ways(text, d, manifest))
    for name, page, code, man, env, expected in FAULTS:
        try:
            t = page(text) if page else text
            dd = derive(code(files)) if code else d
            m = man(manifest) if man else manifest
        except AssertionError as exc:
            print(f"FAIL fault '{name}': {exc}")
            missed += 1
            continue
        got = check_document(t, dd, m, env)
        hit = any(g.startswith(f"{expected}:") for g in got)
        print(
            f"ok   fault '{name}' -> RED ({expected})"
            if hit
            else f"FAIL fault '{name}' not detected; got {got[:3]}"
        )
        missed += 0 if hit else 1
    if check_document(text, d, manifest):
        print("FAIL the clean page no longer passes after the fault runs")
        return 1
    if missed:
        print(f"FTF-1804 data-flow diagrams: {missed} fault(s) not detected")
        return 1
    print(f"FTF-1804 data-flow diagrams tests: all checks passed ({len(FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
