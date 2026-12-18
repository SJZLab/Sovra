#!/usr/bin/env python3
"""FTF-H027-P3b -- the private boundary enforced in the internal placement, and the local-stack
readiness probe through it.

Control-plane ruling (A) and its conditions (2026-12-03):

  manifest     infra/internal/boundary.json loads with the real parser, profile zero_egress, and
               declares exactly the placement's components by their compose DNS names and ports
               (each port one the inventory says the service listens on), each on exactly the
               networks it is reached on (the tightest CIDR over those networks' fixed subnets),
               nothing wider; identity and gateway are empty (the operator adds them); an
               undeclared in-placement name and any outside name classify on no surface
  coverage     every Factory product service carries SOVRA_PRIVATE_BOUNDARY=/etc/sovra/boundary.json
               and the manifest mounted read-only from ${SOVRA_BOUNDARY_MANIFEST:-./boundary.json};
               every service built from the Factory image is either such a carrier or one of the
               two named setup jobs (a new Factory service in neither set is RED)
  test-only    the live test's operator declarations (identity provider and gateway at one private
               address, by IP literal) live only in the test: not in the shipped compose, manifest
               or inventory, nor in FTF-0803; the test adds no container or compose file
  gateway      an enforced boundary that does not declare the configured LiteLLM gateway on
               `gateway` stops the API at start with GatewayNotPermittedError (typed, content-free);
               create_app runs the check after the identity-provider and secret-backend checks
  readiness    with a boundary configured, the readiness probe connects through it on the
               endpoint's surface: a declared endpoint is reached; an undeclared one, a scheme
               mismatch or an unreadable manifest is "not permitted" with no connection and one
               refusal event; a declared name that does not resolve is an outage, never "not
               permitted" (Law 17); with no boundary the probe is unchanged

Criterion ids FTF-H027-P3B-MANIFEST, -COVERAGE, -TESTONLY, -GATEWAY, -READINESS.
Self-injected faults (FAULTS) must each turn it RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p3b.py
"""

from __future__ import annotations

import ast
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.litellm_client import gateway_transport  # noqa: E402

from app.config import docker_local_stack as stack  # noqa: E402
from app.services import environment_preflight  # noqa: E402

FAILURES: list[str] = []
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")

INTERNAL = ROOT / "infra" / "internal"
COMPOSE = INTERNAL / "compose.yaml"
MANIFEST = INTERNAL / "boundary.json"
INVENTORY = INTERNAL / "dependency-inventory.yaml"
PLACEMENT_TEST = ROOT / "tests" / "integration" / "test_internal_placement.py"
PIN_0803 = ROOT / "tests" / "tasks" / "test_ftf_0803.py"
MAIN = ROOT / "apps" / "api" / "app" / "main.py"
GATEWAY = ROOT / "packages" / "litellm_client" / "gateway_transport.py"
STACK = ROOT / "apps" / "api" / "app" / "config" / "docker_local_stack.py"
PREFLIGHT = ROOT / "apps" / "api" / "app" / "services" / "environment_preflight.py"
BOUNDARY = ROOT / "packages" / "security" / "privacy_boundary.py"

MOUNT_PATH = "/etc/sovra/boundary.json"
MOUNT_SOURCE = "${SOVRA_BOUNDARY_MANIFEST:-./boundary.json}"
FACTORY_DOCKERFILE = "infra/internal/factory/Dockerfile"
# Every Factory product service that makes outbound calls carries the boundary.
# FTF-R008-P3c: the upload sweeper too (its database engine and its S3 client are both routed).
CARRIERS = frozenset(
    {"factory-api", "training-worker", "evaluation-worker", "orphan-sweeper", "upload-sweeper"}
)
# Built from the Factory image but not carriers, each with the reason (stated in the PR):
# one-shot setup jobs whose clients are not routed (migrate.py's psycopg, buckets.py's boto3);
# they are covered at the network level only (the internal `data` network, no route out).
SETUP_JOBS = {
    "factory-migrate": "one-shot schema migration (psycopg in migrate.py; not routed)",
    "factory-buckets": "one-shot bucket creation (boto3; not routed)",
    # FTF-R008-P2c-U: on the internal `upload` network only, with the upload store's own identity.
    "upload-bucket": "one-shot upload-store CORS rule, written and read back (boto3; not routed)",
}
# surface -> {(name, scheme, host, port, network)}: the committed manifest, exactly.
EXPECTED: dict[str, set[tuple[str, str, str, int, str]]] = {
    "data": {
        ("postgres", "tcp", "postgres", 5432, "10.231.0.0/24"),
        ("object-store", "http", "seaweedfs-factory", 8333, "10.231.0.0/24"),
        # FTF-R008-P2c-U: the dataset upload store (TLS), on its own internal network.
        ("upload-store", "https", "seaweedfs-upload", 8333, "10.231.5.0/24"),
    },
    "training": {("object-store", "http", "seaweedfs-factory", 8333, "10.231.0.0/24")},
    "registry": {("mlflow", "http", "mlflow", 5000, "10.231.0.0/23")},
    "history": {("temporal", "tcp", "temporal", 7233, "10.231.0.0/23")},
    # FTF-H027-P3c-3b (ruling, option A): nothing on `secrets` -- no Factory process calls OpenBao
    # in this placement, and the API stays off its network (FTF-0803 D198).
    "review": {("argilla", "http", "argilla-server", 6900, "10.231.0.0/22")},
    # FTF-H027-P3c-1a: `browser` is the origin browsers call the API from (the compose file's
    # default front door), not a placement service; tests/tasks/test_ftf_h027_p3c1a.py pins it.
    "browser": {("web-ui", "http", "127.0.0.1", 3000, "127.0.0.1/32")},
}


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _outcome(call: Any) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 -- the outcome under test
        return exc


def _compose() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _inventory() -> dict[str, Any]:
    return yaml.safe_load(INVENTORY.read_text(encoding="utf-8"))


def _listens() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for value in _inventory().values():
        if isinstance(value, list):
            for entry in value:
                if isinstance(entry, dict):
                    found.update(entry.get("listens") or {})
    return found


def _tightest(networks: list[ipaddress.IPv4Network]) -> ipaddress.IPv4Network:
    """The smallest single CIDR that contains every one of `networks`."""
    candidate = networks[0]
    while not all(n.subnet_of(candidate) for n in networks):
        candidate = candidate.supernet()
    return candidate


def test_manifest() -> None:
    cid = "FTF-H027-P3B-MANIFEST"
    boundary = _outcome(lambda: pb.load_private_boundary(MANIFEST))
    check(
        cid,
        f"the committed manifest loads with the real parser ({boundary!r})",
        isinstance(boundary, pb.PrivateBoundary),
    )
    if not isinstance(boundary, pb.PrivateBoundary):
        return
    check(
        cid,
        "profile zero_egress (the placement's networks have no route out)",
        boundary.profile == "zero_egress",
    )
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    got = {
        surface: {(e["name"], e["scheme"], e["host"], e["port"], e["network"]) for e in eps}
        for surface, eps in doc["surfaces"].items()
        if eps
    }
    check(cid, f"exactly the placement's components, nothing else ({got})", got == EXPECTED)
    check(
        cid,
        "identity and gateway are empty: the operator declares their own",
        doc["surfaces"]["identity"] == [] and doc["surfaces"]["gateway"] == [],
    )
    check(
        cid,
        "secrets is empty: no Factory process calls OpenBao in this placement (FTF-H027-P3c-3b)",
        doc["surfaces"]["secrets"] == [],
    )
    compose = _compose()
    services = compose["services"]
    subnets = {
        name: ipaddress.IPv4Network(net["ipam"]["config"][0]["subnet"])
        for name, net in compose["networks"].items()
        if isinstance(net, dict) and net.get("ipam")
    }
    check(
        cid,
        "every internal network has its own fixed subnet, all distinct, in 10.231/16",
        set(subnets) == {"data", "control", "review", "secrets", "upload"}
        and len(set(subnets.values())) == 5
        and all(n.subnet_of(ipaddress.IPv4Network("10.231.0.0/16")) for n in subnets.values()),
    )
    listens = _listens()
    for surface, eps in doc["surfaces"].items():
        if surface == "browser":
            continue  # an origin, not a destination (FTF-H027-P3c-1a pins it)
        for e in eps:
            svc = services.get(e["host"]) or {}
            on = [subnets[n] for n in svc.get("networks") or [] if n in subnets]
            check(
                cid,
                f"{surface}/{e['name']}: the host is a placement service",
                e["host"] in services,
            )
            check(
                cid,
                f"{surface}/{e['name']}: the port is one the inventory says it listens on",
                e["port"] in (listens.get(e["host"]) or []),
            )
            check(
                cid,
                f"{surface}/{e['name']}: the network is exactly the tightest CIDR over "
                f"the service's networks, nothing wider ({e['network']})",
                bool(on) and ipaddress.ip_network(e["network"]) == _tightest(on),
            )
    for url in (
        "http://opensearch:9200/",
        "http://redis:6379/",
        "http://seaweedfs-mlflow:8333/",
        "tcp://opensearch:9200/",
        "https://example.com/",
        "http://mlflow:5001/",
    ):
        check(
            cid,
            f"{url} classifies on no surface",
            all(
                pb.classify_destination(boundary, s, url).endpoint is None
                for s in pb.BOUNDARY_SURFACES
            ),
        )


def coverage_violations(compose: dict[str, Any]) -> list[str]:
    found: list[str] = []

    def from_factory(svc: dict[str, Any]) -> bool:
        build = svc.get("build")
        return (
            (isinstance(build, dict) and build.get("dockerfile") == FACTORY_DOCKERFILE)
            # the built Factory image by name, or a service extending another one
            or "factory" in str(svc.get("image") or "")
            or "extends" in svc
        )

    factory = {name for name, svc in compose["services"].items() if from_factory(svc)}
    unclassified = factory - CARRIERS - set(SETUP_JOBS)
    found += [
        f"{n}: a Factory service that is neither a boundary carrier nor a named setup job"
        for n in sorted(unclassified)
    ]
    for name in sorted(CARRIERS):
        svc = compose["services"].get(name) or {}
        env = svc.get("environment") or {}
        if env.get("SOVRA_PRIVATE_BOUNDARY") != MOUNT_PATH:
            found.append(f"{name}: SOVRA_PRIVATE_BOUNDARY is not {MOUNT_PATH}")
        mounts = [
            v
            for v in svc.get("volumes") or []
            if isinstance(v, dict) and v.get("target") == MOUNT_PATH
        ]
        if mounts != [
            {"type": "bind", "source": MOUNT_SOURCE, "target": MOUNT_PATH, "read_only": True}
        ]:
            found.append(f"{name}: the manifest is not mounted read-only from {MOUNT_SOURCE}")
    for name in sorted(SETUP_JOBS):
        if "SOVRA_PRIVATE_BOUNDARY" in (
            (compose["services"].get(name) or {}).get("environment") or {}
        ):
            found.append(f"{name}: a setup job claims a boundary its clients do not use")
    return found


def test_coverage() -> None:
    cid = "FTF-H027-P3B-COVERAGE"
    compose = _compose()
    found = coverage_violations(compose)
    check(
        cid,
        f"every Factory service is a boundary carrier or a named setup job ({found})",
        found == [],
    )
    for label, svc in (
        ("named by the built image", {"image": "sovra-internal-factory-api"}),
        ("extending a Factory service", {"extends": {"service": "training-worker"}}),
    ):
        other = json.loads(json.dumps(compose))
        other["services"]["new-worker"] = svc
        check(
            cid,
            f"a new Factory service {label} without the boundary is RED",
            any("new-worker" in v for v in coverage_violations(other)),
        )
    extra = json.loads(json.dumps(compose))
    extra["services"]["new-factory-worker"] = {
        "build": {"context": "../..", "dockerfile": FACTORY_DOCKERFILE}
    }
    check(
        cid,
        "a new Factory service without the boundary is RED",
        any("new-factory-worker" in v for v in coverage_violations(extra)),
    )


def test_test_only() -> None:
    """The test's operator declarations (identity provider and gateway at one private address)
    live only in the placement test: never in the shipped compose, manifest or inventory, and the
    test adds no container or compose file of its own (Control-plane ruling, 06:08Z)."""
    cid = "FTF-H027-P3B-TESTONLY"
    text = PLACEMENT_TEST.read_text(encoding="utf-8")
    m = re.search(r'^OPERATOR_SERVICES_ADDRESS = "([0-9.]+)"$', text, re.M)
    address = m.group(1) if m else ""
    check(cid, "the placement test names its operator address", bool(address))
    for key, port in (
        ("SOVRA_OIDC_TOKEN_ENDPOINT", 8080),
        ("SOVRA_OIDC_JWKS_URI", 8080),
        ("SOVRA_LITELLM_GATEWAY_URL", 4000),
    ):
        check(
            cid,
            f"{key} points at the operator address by IP literal (no name to resolve)",
            re.search(rf'"{key}": "http://{re.escape(address)}:{port}[/"]', text) is not None,
        )
    for path in (COMPOSE, MANIFEST, INVENTORY, PIN_0803):
        check(
            cid,
            f"{path.name} does not name the test's operator address",
            address not in path.read_text(encoding="utf-8"),
        )
    check(
        cid,
        "the placement test starts no container of its own and loads no extra compose file",
        '"docker", "run", "-d"' not in text
        and "LIVE_COMPOSE_OVERRIDES" not in text
        and not (ROOT / "tests" / "integration" / "placement_boundary").exists(),
    )


def _boundary(**surfaces_in: list[dict[str, Any]]) -> pb.PrivateBoundary:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    doc["surfaces"] = surfaces
    return pb.parse_private_boundary(doc)


def test_gateway() -> None:
    cid = "FTF-H027-P3B-GATEWAY"
    gw = {
        "name": "litellm",
        "scheme": "http",
        "host": "gw.internal",
        "port": 4000,
        "network": "10.9.0.0/24",
    }
    declared = _boundary(gateway=[gw])
    empty = _boundary()
    require = gateway_transport.require_gateway_in_boundary
    for label, url, boundary, ok in (
        ("no boundary", "https://public.example:443", None, True),
        ("no gateway configured", None, empty, True),
        ("an empty gateway setting", "", empty, True),
        ("declared exactly", "http://gw.internal:4000", declared, True),
        ("declared, with a trailing slash", "http://gw.internal:4000/", declared, True),
        ("declared, with a path", "http://gw.internal:4000/v1", declared, True),
        ("undeclared host", "http://other.internal:4000", declared, False),
        ("declared host, other port", "http://gw.internal:4001", declared, False),
        ("declared host, other scheme", "https://gw.internal:4000", declared, False),
        ("nothing declared", "http://gw.internal:4000", empty, False),
    ):
        out = _outcome(lambda u=url, b=boundary: require(u, b))
        if ok:
            check(cid, f"{label}: admitted ({out!r})", out is None)
        else:
            check(
                cid,
                f"{label}: GatewayNotPermittedError, typed and content-free ({out!r})",
                type(out) is gateway_transport.GatewayNotPermittedError
                and out.code == "gateway_not_permitted_by_private_boundary"
                and "internal" not in str(out),
            )
    tree = ast.parse(MAIN.read_text(encoding="utf-8"))
    create = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "create_app"
    )
    order = [
        c.func.id
        for c in ast.walk(create)
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
    ]
    check(
        cid,
        "create_app checks the gateway after the identity provider and secret backend",
        "require_gateway_in_boundary" in order
        and order.index("require_identity_provider_in_boundary")
        < order.index("require_secret_backend_in_boundary")
        < order.index("require_gateway_in_boundary"),
    )
    call = next(
        c
        for c in ast.walk(create)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Name)
        and c.func.id == "require_gateway_in_boundary"
    )
    check(
        cid,
        "create_app passes the configured SOVRA_LITELLM_GATEWAY_URL and the boundary",
        "SOVRA_LITELLM_GATEWAY_URL" in ast.unparse(call.args[0])
        and ast.unparse(call.args[1]) == "boundary",
    )


class _Listener:
    def __init__(self) -> None:
        self.accepts = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepts += 1
            conn.close()


class _ProcessBoundary:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        if self.boundary == "broken":
            os.environ[pb.BOUNDARY_ENV_VAR] = str(ROOT / "no-such-manifest.yaml")
        elif self.boundary is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
            pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def _settle(listener: _Listener, before: int) -> int:
    for _ in range(50):
        if listener.accepts != before:
            break
        threading.Event().wait(0.02)
    return listener.accepts - before


def test_readiness() -> None:
    cid = "FTF-H027-P3B-READINESS"
    lis = _Listener()
    port = lis.port
    tcp = {
        "name": "db",
        "scheme": "tcp",
        "host": "127.0.0.1",
        "port": port,
        "network": "127.0.0.1/32",
    }
    http = {
        "name": "gw",
        "scheme": "http",
        "host": "127.0.0.1",
        "port": port,
        "network": "127.0.0.1/32",
    }
    named = {
        "name": "nx",
        "scheme": "tcp",
        "host": "nothing.invalid",
        "port": port,
        "network": "10.0.0.0/8",
    }
    data_only = _boundary(data=[tcp])
    endpoint = stack.ServiceEndpoint("postgres", "127.0.0.1", port)
    cases: list[tuple[str, Any, stack.ServiceEndpoint, str, int, tuple[str, ...]]] = [
        ("declared on data", data_only, endpoint, "ok", 1, ()),
        (
            "declared on history",
            _boundary(history=[tcp]),
            stack.ServiceEndpoint("temporal", "127.0.0.1", port, surface="history"),
            "ok",
            1,
            (),
        ),
        (
            "declared on gateway over http",
            _boundary(gateway=[http]),
            stack.ServiceEndpoint("gw", "127.0.0.1", port, surface="gateway", scheme="http"),
            "ok",
            1,
            (),
        ),
        (
            "declared only on data, probed on history",
            data_only,
            stack.ServiceEndpoint("temporal", "127.0.0.1", port, surface="history"),
            "refused",
            0,
            ("history",),
        ),
        (
            "declared only on data, probed on gateway",
            data_only,
            stack.ServiceEndpoint("gw", "127.0.0.1", port, surface="gateway", scheme="http"),
            "refused",
            0,
            ("gateway",),
        ),
        (
            "declared tcp, probed as http",
            data_only,
            stack.ServiceEndpoint("postgres", "127.0.0.1", port, scheme="http"),
            "refused",
            0,
            ("data",),
        ),
        ("nothing declared", _boundary(), endpoint, "refused", 0, ("data",)),
        ("a manifest that cannot be read", "broken", endpoint, "refused", 0, ()),
        (
            "a declared name that does not resolve",
            _boundary(data=[named]),
            stack.ServiceEndpoint("postgres", "nothing.invalid", port),
            "outage",
            0,
            (),
        ),
        ("no boundary", None, endpoint, "ok", 1, ()),
        (
            "no boundary, history",
            None,
            stack.ServiceEndpoint("temporal", "127.0.0.1", port, surface="history"),
            "ok",
            1,
            (),
        ),
        (
            "no boundary, gateway",
            None,
            stack.ServiceEndpoint("gw", "127.0.0.1", port, surface="gateway", scheme="http"),
            "ok",
            1,
            (),
        ),
    ]
    for label, boundary, ep, expect, dialled, events in cases:
        before = lis.accepts
        with _ProcessBoundary(boundary):
            events_before = len(pb.refusal_events())
            out = stack.check_tcp_reachable(ep, timeout=5.0)
            got_events = tuple(s for s, _c in pb.refusal_events()[events_before:])
        reached = _settle(lis, before)
        if expect == "ok":
            ok = out.healthy and out.detail.endswith(" ok")
        elif expect == "refused":
            ok = not out.healthy and out.detail.startswith("not permitted by the private boundary")
        else:
            ok = not out.healthy and "failed" in out.detail and "not permitted" not in out.detail
        check(
            cid,
            f"{label}: {expect}, {dialled} connection(s), events {events} ({out}, "
            f"{reached}, {got_events})",
            ok and reached == dialled and (got_events == events or boundary == "broken"),
        )
    # The connection goes to the one validated address, never to the declared name again (a
    # second resolution could answer outside the declared network).
    import unittest.mock

    name = "pg.p3b.test"
    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.create_connection
    dials: list[Any] = []

    def getaddrinfo(host: Any, port_: Any, *args: Any, **kwargs: Any) -> Any:
        if host == name:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port_))
            ]
        return real_getaddrinfo(host, port_, *args, **kwargs)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        dials.append(address)
        return real_connect(address, *args, **kwargs)

    named_ep = {
        "name": "pg",
        "scheme": "tcp",
        "host": name,
        "port": port,
        "network": "127.0.0.1/32",
    }
    with (
        unittest.mock.patch("socket.getaddrinfo", getaddrinfo),
        unittest.mock.patch("socket.create_connection", create_connection),
        _ProcessBoundary(_boundary(data=[named_ep])),
    ):
        out = stack.check_tcp_reachable(stack.ServiceEndpoint("postgres", name, port), timeout=5.0)
    check(
        cid,
        f"a declared name is dials at its pinned address only ({out}, {dials})",
        out.healthy and dials == [("127.0.0.1", port)],
    )
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
    probe.close()  # nothing listens there now
    closed = stack.ServiceEndpoint("postgres", "127.0.0.1", free_port)
    out = stack.check_tcp_reachable(closed, timeout=2.0)
    check(
        cid,
        f"no boundary, nothing listening: failed, as before ({out})",
        not out.healthy and "failed" in out.detail,
    )
    config = stack.StackConfig.from_env({})
    check(
        cid,
        "the stack's endpoints carry their surfaces: postgres data/tcp, temporal "
        "history/tcp, s3 data/http",
        [(e.service, e.surface, e.scheme) for e in config.endpoints()]
        == [("postgres", "data", "tcp"), ("temporal", "history", "tcp"), ("s3", "data", "http")],
    )
    seen: list[stack.ServiceEndpoint] = []

    def recording(
        endpoint: stack.ServiceEndpoint, timeout: float = stack.DEFAULT_TIMEOUT_SECONDS
    ) -> stack.ReadinessResult:
        seen.append(endpoint)
        return stack.ReadinessResult(endpoint.service, True, "ok")

    original = environment_preflight.check_tcp_reachable
    environment_preflight.check_tcp_reachable = recording
    try:
        environment_preflight.check_litellm_gateway(
            {"SOVRA_LITELLM_GATEWAY_URL": "http://gw.internal:4000"}
        )
    finally:
        environment_preflight.check_tcp_reachable = original
    check(
        cid,
        f"the gateway preflight probes on gateway with the URL's scheme ({seen})",
        [(e.surface, e.scheme, e.host, e.port) for e in seen]
        == [("gateway", "http", "gw.internal", 4000)],
    )


def test_preflight_and_start() -> None:
    """The gateway preflight's every branch, exactly (its probe now names the gateway surface),
    and create_app's gateway start check through the real app factory."""
    cid = "FTF-H027-P3B-GATEWAY"
    pf = environment_preflight
    blocked, available = pf.PreflightStatus.BLOCKED_EXTERNAL, pf.PreflightStatus.AVAILABLE
    seen: list[stack.ServiceEndpoint] = []
    healthy = {"value": True}

    def recording(
        endpoint: stack.ServiceEndpoint, timeout: float = stack.DEFAULT_TIMEOUT_SECONDS
    ) -> stack.ReadinessResult:
        seen.append(endpoint)
        return stack.ReadinessResult(endpoint.service, healthy["value"], "probe-detail")

    original = pf.check_tcp_reachable
    pf.check_tcp_reachable = recording
    try:
        for label, url, ok, expected, probed in (
            (
                "unset",
                None,
                True,
                pf.PreflightResult(
                    "litellm_gateway",
                    blocked,
                    "SOVRA_LITELLM_GATEWAY_URL is not set",
                    "platform operator",
                    "bind the organization's existing LiteLLM gateway base URL " "(Section 77.3)",
                ),
                [],
            ),
            (
                "blank",
                "  \t",
                True,
                pf.PreflightResult(
                    "litellm_gateway",
                    blocked,
                    "SOVRA_LITELLM_GATEWAY_URL is not set",
                    "platform operator",
                    "bind the organization's existing LiteLLM gateway base URL " "(Section 77.3)",
                ),
                [],
            ),
            (
                "no host",
                "http://",
                True,
                pf.PreflightResult(
                    "litellm_gateway",
                    blocked,
                    "SOVRA_LITELLM_GATEWAY_URL has no host",
                    "platform operator",
                    "correct SOVRA_LITELLM_GATEWAY_URL to a real reachable gateway " "URL",
                ),
                [],
            ),
            (
                "unreachable",
                "http://gw.internal:4000",
                False,
                pf.PreflightResult(
                    "litellm_gateway",
                    blocked,
                    "configured gateway route is stale/unreachable: probe-detail",
                    "platform operator",
                    "restore or repoint the LiteLLM gateway route, then re-run " "preflight",
                ),
                [("gateway", "http", "gw.internal", 4000)],
            ),
            (
                "reachable",
                "http://gw.internal:4000",
                True,
                pf.PreflightResult("litellm_gateway", available, "reachable at gw.internal:4000"),
                [("gateway", "http", "gw.internal", 4000)],
            ),
            (
                "default https port",
                "https://gw.internal",
                True,
                pf.PreflightResult("litellm_gateway", available, "reachable at gw.internal:443"),
                [("gateway", "https", "gw.internal", 443)],
            ),
            (
                "surrounding whitespace",
                "\u00a0http://gw.internal:4000 ",
                True,
                pf.PreflightResult("litellm_gateway", available, "reachable at gw.internal:4000"),
                [("gateway", "http", "gw.internal", 4000)],
            ),
        ):
            seen.clear()
            healthy["value"] = ok
            env = {} if url is None else {"SOVRA_LITELLM_GATEWAY_URL": url}
            out = _outcome(lambda e=env: pf.check_litellm_gateway(e))
            got = [(e.surface, e.scheme, e.host, e.port) for e in seen]
            check(
                cid,
                f"gateway preflight, {label}: {expected} ({out!r}, {got})",
                out == expected and got == probed,
            )
    finally:
        pf.check_tcp_reachable = original

    from packages.security.boundary_database import PlatformDatabaseNotPermittedError
    from packages.security.browser_origin import BrowserOriginNotPermittedError

    idp = {
        "name": "idp",
        "scheme": "https",
        "host": "idp.internal.example",
        "port": 443,
        "network": "10.0.0.0/8",
    }
    gw = {
        "name": "litellm",
        "scheme": "https",
        "host": "litellm.internal.example",
        "port": 443,
        "network": "10.0.0.0/8",
    }
    web = {
        "name": "web-ui",
        "scheme": "https",
        "host": "factory.internal.example",
        "port": 443,
        "network": "10.0.0.0/8",
    }
    app_env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app:s3cr3t@db.internal:5432/sovra",
        "SOVRA_LITELLM_GATEWAY_URL": "https://litellm.internal.example:443",
        "SOVRA_PRIVACY_POLICY": "standard",
        "SOVRA_TLS_VERIFY": "true",
        "SOVRA_MAX_TRAINING_BUDGET_USD": "500.00",
        "SOVRA_LITELLM_API_KEY_SECRET_REF": "vault://sovra/litellm-api-key",
        "SOVRA_DATABASE_PASSWORD_SECRET_REF": "openbao://sovra/db-password",
        "SOVRA_OIDC_ISSUER": "https://idp.internal.example",
        "SOVRA_OIDC_CLIENT_ID": "sovra-factory",
        "SOVRA_OIDC_CLIENT_SECRET_REF": "vault://sovra/oidc-client-secret",
        "SOVRA_OIDC_REDIRECT_URI": "https://factory.internal.example/auth/callback",
        "SOVRA_OIDC_AUTHORIZATION_ENDPOINT": "https://idp.internal.example/authorize",
        "SOVRA_OIDC_TOKEN_ENDPOINT": "https://idp.internal.example:443/token",
        "SOVRA_OIDC_JWKS_URI": "https://idp.internal.example:443/jwks",
        "SOVRA_SESSION_SIGNING_KEY_SECRET_REF": "vault://sovra/session-signing-key",
        "SOVRA_OIDC_ALLOWED_ORIGIN": "https://factory.internal.example",
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": "not-a-real-secret",
        "SOVRA_SESSION_SIGNING_KEY_VALUE": "not-a-real-signing-key",
    }
    old = {k: os.environ.get(k) for k in app_env}
    os.environ.update(app_env)
    try:
        import app.main as main_module

        refusals: tuple[tuple[str, Any, type[Exception]], ...] = (
            (
                "identity declared, no gateway",
                _boundary(identity=[idp]),
                gateway_transport.GatewayNotPermittedError,
            ),
            # past the gateway check: since FTF-H027-P3c-1a the browser origin's start check,
            # then the undeclared platform database
            (
                "identity and gateway declared",
                _boundary(identity=[idp], gateway=[gw]),
                BrowserOriginNotPermittedError,
            ),
            (
                "identity, gateway and browser origin declared",
                _boundary(identity=[idp], gateway=[gw], browser=[web]),
                PlatformDatabaseNotPermittedError,
            ),
        )
        for label, boundary, refusal in refusals:
            with _ProcessBoundary(boundary):
                out = _outcome(main_module.create_app)
            check(cid, f"create_app, {label}: {refusal.__name__} ({out!r})", type(out) is refusal)
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    err = gateway_transport.GatewayNotPermittedError()
    check(
        cid,
        "the refusal's message is the stated one",
        str(err) == "the LiteLLM gateway host is not permitted by the private boundary",
    )


def test_connect_inputs() -> None:
    """connect_in_boundary refuses a malformed destination before anything else, recorded."""
    cid = "FTF-H027-P3B-READINESS"
    boundary = _boundary()
    for label, host, port in (
        ("port 0", "127.0.0.1", 0),
        ("port 65536", "127.0.0.1", 65536),
        ("an empty host", "", 5432),
        ("a non-string host", 7, 5432),
        ("a non-integer port", "127.0.0.1", "5432"),
    ):
        before = len(pb.refusal_events())
        out = _outcome(
            lambda h=host, p=port: pb.connect_in_boundary(boundary, "data", "tcp", h, p, 1.0)
        )
        events = pb.refusal_events()[before:]
        check(
            cid,
            f"connect_in_boundary, {label}: refused as not a host and port ({out!r})",
            type(out) is pb.DestinationOutsideBoundaryError
            and str(out) == "destination is not a host and port"
            and len(events) == 1
            and events[0][0] == "data",
        )
    config = stack.StackConfig.from_env()
    check(
        cid,
        "with no mapping given, the stack configuration reads the process environment",
        config.postgres.host == os.environ.get("SOVRA_STACK_POSTGRES_HOST", "postgres"),
    )
    os.environ["SOVRA_STACK_POSTGRES_HOST"] = "pg.from-environ"
    try:
        check(
            cid,
            "the process environment's host is used",
            stack.StackConfig.from_env().postgres.host == "pg.from-environ",
        )
    finally:
        os.environ.pop("SOVRA_STACK_POSTGRES_HOST", None)


FAULTS: list[tuple[Path, str, str, str]] = [
    (
        COMPOSE,
        "factory-api without SOVRA_PRIVATE_BOUNDARY",
        r"(SOVRA_SESSION_SIGNING_KEY_SECRET_REF:\?\}\n)"
        r"      SOVRA_PRIVATE_BOUNDARY: /etc/sovra/boundary\.json\n",
        r"\1",
    ),
    (
        COMPOSE,
        "a Factory service's manifest mounted writable",
        r"read_only: true\}",
        "read_only: false}",
    ),
    (
        COMPOSE,
        "the control network's subnet changed",
        r"subnet: 10\.231\.1\.0/24",
        "subnet: 10.231.9.0/24",
    ),
    (
        MANIFEST,
        "MLflow's network widened",
        r'"port": 5000, "network": "10\.231\.0\.0/23"',
        '"port": 5000, "network": "10.231.0.0/16"',
    ),
    (
        MANIFEST,
        "an undeclared in-placement component declared",
        r'"review": \[\n',
        '"review": [\n      {"name": "opensearch", "scheme": "http", "host": "opensearch",'
        ' "port": 9200, "network": "10.231.2.0/24"},\n',
    ),
    (
        MANIFEST,
        "the identity provider pre-declared in the committed file",
        r'"identity": \[\]',
        '"identity": [{"name": "idp", "scheme": "http", "host": "idp", "port": 8080,'
        ' "network": "10.231.1.0/24"}]',
    ),
    (INVENTORY, "the test's operator address in the inventory", r"\n", "\n# 10.231.1.250\n"),
    (
        GATEWAY,
        "the gateway check inverted",
        r"\.endpoint is None:\n        raise GatewayNotPermittedError",
        ".endpoint is not None:\n        raise GatewayNotPermittedError",
    ),
    (
        MAIN,
        "create_app without the gateway check",
        r"    require_gateway_in_boundary\(os\.environ\.get\("
        r"\"SOVRA_LITELLM_GATEWAY_URL\"\), boundary\)\n",
        "",
    ),
    (
        STACK,
        "the history probe on the wrong surface",
        r'boundary, "history", endpoint\.scheme',
        'boundary, "data", endpoint.scheme',
    ),
    (
        STACK,
        "a refusal reported as reachable",
        r"    except refusals as exc:\n",
        "    except refusals as exc:\n"
        "        return ReadinessResult(endpoint.service, True, 'tcp connect ok')\n",
    ),
    (
        STACK,
        "an unresolved declared name reported as not permitted",
        r"outage = \(OSError, BoundaryTransportError\)",
        "outage = (OSError,)",
    ),
    (
        STACK,
        "the boundary bypassed when it is set",
        r"    if _BOUNDARY_ENV_VAR not in os\.environ:\n        return socket",
        "    if True:\n        return socket",
    ),
    (
        BOUNDARY,
        "a probe refusal not recorded",
        r"(def connect_in_boundary\(.*?)except BOUNDARY_REFUSALS as exc:\n"
        r"        _record_refusal\(surface, exc\)\n",
        r"\1except BOUNDARY_REFUSALS as exc:\n",
    ),
    (PREFLIGHT, "the gateway preflight probed on data", r'surface="gateway",', 'surface="data",'),
    (
        BOUNDARY,
        "the probe dials the declared name instead of the pinned address",
        r"socket\.create_connection\(\(pinned, endpoint\.port\)",
        "socket.create_connection((host, endpoint.port)",
    ),
]


def run_faults() -> None:
    originals = {path: path.read_text(encoding="utf-8") for path, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement, originals[path], count=1, flags=re.S)
            check("FTF-H027-P3B-FAULT", f"fault pattern matches: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P3B_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P3B-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            path.write_text(text, encoding="utf-8")
    for path, text in originals.items():
        check(
            "FTF-H027-P3B-FAULT",
            f"restored byte-identical: {path.name}",
            path.read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    test_manifest()
    test_coverage()
    test_test_only()
    test_gateway()
    test_readiness()
    test_preflight_and_start()
    test_connect_inputs()
    if os.environ.get("FTFH027P3B_SUITE_FAULT") != "1" and not FAILURES and not UNDER_MUTATION_GATE:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3b: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P3b: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
