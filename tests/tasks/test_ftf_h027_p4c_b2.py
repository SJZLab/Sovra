#!/usr/bin/env python3
"""FTF-H027-P4c-B2 -- component-binding health checks through the declared private boundary.

Control-plane ruling (2026-12-02, P4c-B item 3):
- the health check's surface follows the binding's component kind (MLflow -> registry,
  Argilla -> review, LiteLLM -> gateway, Temporal -> history);
- an unknown kind is refused;
- the destination is taken from the stored binding and checked before any connection;
- a refusal is reported as "not permitted by the private boundary" (typed), never as unhealthy
  or down, and it does not change the binding's health state.

Against one real local stand-in HTTP server and the real boundary module:

  per kind, declared on its surface        healthy (http_200), the stand-in reached
  per kind, declared only on another       ComponentBindingNotPermittedError, no request,
  surface, or nothing declared             one refusal event on the kind's surface
  per kind, no boundary                    healthy, exactly as before (FTF-R002 unchanged)
  vLLM (no surface), boundary enforced     refused before any request, event on `unknown`
  vLLM, no boundary                        healthy, exactly as before
  a configured boundary that does not load refused
  worker_package / gRPC target             unknown, never probed (unchanged)
  validate_component_binding               on a refusal the stored health result, detail and
                                           time are unchanged and no audit row is written;
                                           the binding's own kind picks the surface
  the validate route                       403 with the refusal's code, over HTTP

Criterion ids FTF-H027-P4C-B2-<SURFACE>, FTF-H027-P4C-B2-UNMAPPED, FTF-H027-P4C-B2-STATE,
FTF-H027-P4C-B2-ROUTE. Self-injected faults (FAULTS) must each turn it RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p4c_b2.py
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

import app.component_bindings.component_binding_crud as crud  # noqa: E402
import app.component_bindings.component_binding_routes as routes  # noqa: E402

FAILURES: list[str] = []
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


class _Server:
    requests = 0


def _stand_in() -> tuple[int, _Server]:
    state = _Server()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            state.requests += 1
            body = b"ok"
            if self.path.startswith("/v1/secret/data/"):  # OpenBao KV v2
                body = json.dumps(
                    {"data": {"data": {"api_key": "sk-dev"}, "metadata": {"version": 1}}}
                ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


PORT, SERVER = _stand_in()
ENDPOINT = f"http://127.0.0.1:{PORT}/health"
EP = {
    "name": "component",
    "scheme": "http",
    "host": "127.0.0.1",
    "port": PORT,
    "network": "127.0.0.1/32",
}
POLICY = ConnectionPolicy(
    name="p4cb2",
    allowed_schemes=frozenset({"http"}),
    allowed_ports=frozenset({PORT}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
)
KINDS = {"mlflow": "registry", "argilla": "review", "litellm": "gateway", "temporal": "history"}


def _boundary(**surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c-b2",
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
        pb._RUNTIME.clear()
        if self.boundary == "broken":
            os.environ[pb.BOUNDARY_ENV_VAR] = str(ROOT / "no-such-manifest.yaml")
        elif self.boundary is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
            pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def _outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 -- the outcome under test
        return exc


def _health(kind: str | None, **kw: Any) -> Any:
    return _outcome(
        partial(
            crud.compute_health,
            deployment_mode=kw.get("mode", "internal_service"),
            approved_endpoint=kw.get("endpoint", ENDPOINT),
            policy=POLICY,
            component_key=kind,
        )
    )


# FTF-H027-P3c-2: a manifest that does not load is first recorded where it is loaded
# (`boundary_manifest_invalid`, once per refused operation), then the caller's own refusal.
_MANIFEST_INVALID = (("unknown", "boundary_manifest_invalid"),)


def _refused(out: Any) -> bool:
    return (
        type(out) is crud.ComponentBindingNotPermittedError
        and out.code == "component_not_permitted_by_private_boundary"
        and str(out) == "the component endpoint is not permitted by the private boundary"
        and "127.0.0.1" not in str(out)
    )


def test_surfaces() -> None:
    check(
        "FTF-H027-P4C-B2-SURFACES",
        f"the kind-to-surface table is the ruling's ({dict(crud.COMPONENT_HEALTH_SURFACES)})",
        dict(crud.COMPONENT_HEALTH_SURFACES) == KINDS,
    )
    for kind, surface in KINDS.items():
        cid = f"FTF-H027-P4C-B2-{surface.upper()}"
        other = next(s for s in KINDS.values() if s != surface)
        for label, boundary, allowed in (
            (f"declared on {surface}", _boundary(**{surface: [EP]}), True),
            (f"declared only on {other}", _boundary(**{other: [EP]}), False),
            ("nothing declared", _boundary(), False),
            ("no boundary", None, True),
        ):
            before = SERVER.requests
            with _ProcessBoundary(boundary):
                events_before = len(pb.refusal_events())
                out = _health(kind)
                events = pb.refusal_events()[events_before:]
            reached = SERVER.requests - before
            if allowed:
                check(
                    cid,
                    f"{kind}, {label}: healthy through the probe ({out!r}, {reached}, {events})",
                    out == ("healthy", "http_200") and reached == 1 and events == (),
                )
            else:
                check(
                    cid,
                    f"{kind}, {label}: refused as not permitted, no request, one refusal event on "
                    f"{surface} ({out!r}, {reached}, {events})",
                    _refused(out) and reached == 0 and len(events) == 1 and events[0][0] == surface,
                )
        before = SERVER.requests
        with _ProcessBoundary("broken"):
            out = _health(kind)
        check(
            cid,
            f"{kind}, a configured boundary that does not load: refused ({out!r})",
            _refused(out) and SERVER.requests == before,
        )


def test_unmapped() -> None:
    cid = "FTF-H027-P4C-B2-UNMAPPED"
    for label, boundary in (
        (
            "a boundary declaring the endpoint on every kind's surface",
            _boundary(**{s: [EP] for s in KINDS.values()}),
        ),
        ("an empty boundary", _boundary()),
        ("a configured boundary that does not load", "broken"),
    ):
        for kind in ("vllm", None, "unknown-kind"):
            before = SERVER.requests
            with _ProcessBoundary(boundary):
                events_before = len(pb.refusal_events())
                out = _health(kind)
                events = pb.refusal_events()[events_before:]
            check(
                cid,
                f"kind {kind!r}, {label}: refused before any request, event on unknown "
                f"({out!r}, {events})",
                _refused(out)
                and SERVER.requests == before
                and events
                == _MANIFEST_INVALID * (boundary == "broken")
                + (("unknown", "component_not_permitted_by_private_boundary"),),
            )
    for kind in ("vllm", None):
        before = SERVER.requests
        out = _health(kind)
        check(
            cid,
            f"kind {kind!r}, no boundary: probed exactly as before ({out!r})",
            out == ("healthy", "http_200") and SERVER.requests - before == 1,
        )
    with _ProcessBoundary(_boundary()):
        before = SERVER.requests
        worker = _health("axolotl", mode="worker_package", endpoint=None)
        grpc = _health("temporal", endpoint="temporal.internal:7233")
    check(
        cid,
        f"a worker package and a gRPC target are never probed, boundary or not ({worker}, {grpc})",
        worker == ("unknown", "worker_package_no_endpoint")
        and grpc == ("unknown", "non_http_endpoint_not_probed")
        and SERVER.requests == before,
    )
    with _ProcessBoundary(None):
        denied = _outcome(
            partial(
                crud.compute_health,
                deployment_mode="internal_service",
                approved_endpoint=ENDPOINT,
                policy=crud.default_component_health_policy(),
                component_key="mlflow",
            )
        )
    check(
        cid,
        f"no boundary: a caller-policy denial stays the FTF-R002 health result ({denied})",
        denied == ("unhealthy", "destination_denied"),
    )


def test_state() -> None:
    """validate_component_binding: the stored binding's kind picks the surface, and a refusal
    leaves its health state and audit trail as they were."""
    cid = "FTF-H027-P4C-B2-STATE"
    checked_before = datetime(2026, 1, 1, tzinfo=UTC)
    audits: list[object] = []
    originals = {n: getattr(crud, n) for n in ("_fetch_or_raise", "write_audit_event")}
    actor = crud.ActorInfo(actor_type="user", actor_id="admin", request_id="r")
    try:
        for kind, surface in (("mlflow", "registry"), ("argilla", "review")):
            binding = SimpleNamespace(
                id=uuid.uuid4(),
                component_key=kind,
                deployment_mode="internal_service",
                approved_endpoint=ENDPOINT,
                health_result="healthy",
                health_detail="http_200",
                health_checked_at=checked_before,
                updated_at=checked_before,
            )
            crud._fetch_or_raise = lambda *_a, b=binding, **_k: b
            crud.write_audit_event = lambda *a, **k: audits.append((a, k))  # type: ignore[assignment]
            context = SimpleNamespace(organization_id=uuid.uuid4())
            other = next(s for s in KINDS.values() if s != surface)
            audits.clear()
            with _ProcessBoundary(_boundary(**{other: [EP]})):
                out = _outcome(
                    partial(
                        crud.validate_component_binding,
                        None,  # type: ignore[arg-type]
                        context,  # type: ignore[arg-type]
                        binding.id,
                        policy=POLICY,
                        actor=actor,
                    )
                )
            check(
                cid,
                f"{kind} declared only on {other}: refused, the stored health untouched and no "
                f"audit row ({out!r}, {binding.health_result}, {binding.health_detail})",
                _refused(out)
                and (binding.health_result, binding.health_detail) == ("healthy", "http_200")
                and binding.health_checked_at == checked_before
                and binding.updated_at == checked_before
                and audits == [],
            )
            binding.health_result = "unknown"
            with _ProcessBoundary(_boundary(**{surface: [EP]})):
                out = _outcome(
                    partial(
                        crud.validate_component_binding,
                        None,  # type: ignore[arg-type]
                        context,  # type: ignore[arg-type]
                        binding.id,
                        policy=POLICY,
                        actor=actor,
                    )
                )
            check(
                cid,
                f"{kind} declared on {surface}: the binding's own kind routes it, health recorded "
                f"({binding.health_result}, {binding.health_detail}, {len(audits)} audit row)",
                out is binding
                and (binding.health_result, binding.health_detail) == ("healthy", "http_200")
                and binding.health_checked_at != checked_before
                and len(audits) == 1,
            )
    finally:
        for name, value in originals.items():
            setattr(crud, name, value)


def test_vllm_route() -> None:
    """With the boundary enforced, validating a vLLM binding through the real validate route and
    CRUD answers 403, makes no request, writes no audit row and leaves the binding as it was."""
    cid = "FTF-H027-P4C-B2-UNMAPPED"
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    admin = AuthenticatedPrincipal(issuer="https://issuer.example", subject="admin-1")
    checked = datetime(2026, 1, 1, tzinfo=UTC)
    binding = SimpleNamespace(
        id=uuid.uuid4(),
        component_key="vllm",
        organization_id=uuid.uuid4(),
        project_scope=None,
        security_zone_scope="default",
        network_policy_identity=None,
        compatibility_lock_reference=None,
        row_version=1,
        created_at=checked,
        deployment_mode="internal_service",
        approved_endpoint=ENDPOINT,
        health_result="healthy",
        health_detail="http_200",
        health_checked_at=checked,
        updated_at=checked,
    )
    audits: list[object] = []

    @contextlib.contextmanager
    def no_session(*_a: object, **_k: object) -> Any:
        yield None

    saved_crud = {n: getattr(crud, n) for n in ("_fetch_or_raise", "write_audit_event")}
    saved_routes = {"tenant_scoped_session_for": routes.tenant_scoped_session_for}
    crud._fetch_or_raise = lambda *_a, **_k: binding  # type: ignore[assignment]
    crud.write_audit_event = lambda *a, **k: audits.append((a, k))  # type: ignore[assignment]
    routes.tenant_scoped_session_for = no_session
    try:
        no_factory: Any = None
        app = FastAPI()
        app.include_router(
            routes.build_component_binding_router(
                no_factory,
                principal_resolver=lambda _r: admin,
                role_lookup=lambda _i, _s, _o: Role.ORGANIZATION_ADMIN,
                health_policy_factory=lambda: POLICY,
            )
        )
        before = SERVER.requests
        with _ProcessBoundary(_boundary(**{s: [EP] for s in KINDS.values()})):
            response = TestClient(app).post(
                f"/api/v1/organizations/{uuid.uuid4()}/component-bindings/{binding.id}/validate"
            )
        reached = SERVER.requests - before
        after_refusal = (binding.health_result, binding.health_checked_at, len(audits))
        before = SERVER.requests
        unbounded = TestClient(app).post(
            f"/api/v1/organizations/{uuid.uuid4()}/component-bindings/{binding.id}/validate"
        )
        probed = SERVER.requests - before
    finally:
        for name, value in saved_crud.items():
            setattr(crud, name, value)
        for name, value in saved_routes.items():
            setattr(routes, name, value)
    check(
        cid,
        f"vLLM under an enforced boundary: 403 with the code, no request, no audit row, the "
        f"binding unchanged ({response.status_code}, {reached}, {after_refusal})",
        response.status_code == 403
        and response.json().get("detail") == "component_not_permitted_by_private_boundary"
        and reached == 0
        and after_refusal == ("healthy", checked, 0),
    )
    check(
        cid,
        f"vLLM with no boundary: probed and recorded as before ({unbounded.status_code}, {probed})",
        unbounded.status_code == 200 and probed == 1 and len(audits) == 1,
    )


def test_secret_backend_guard() -> None:
    """Certifier advisory 2 (FTF-H027-P4c-B): with no private boundary the OpenBao read goes
    through the FTF-H006 guard -- a cloud-metadata or link-local address is refused (typed,
    content-free, no request), while a local development server is still reached."""
    from packages.litellm_client import secret_manager_integration as smi

    cid = "FTF-H027-P4C-B2-SECRETS"
    ref = "openbao://secret/factory/org1/api_key"
    before = SERVER.requests
    dev = _outcome(
        partial(
            smi.resolve_secret_ref,
            ref,
            config=smi.OpenBaoConfig(address=f"http://127.0.0.1:{PORT}", token="t"),
        )
    )
    check(
        cid,
        f"no boundary: a local development OpenBao is read through the guard ({dev!r})",
        dev == "sk-dev" and SERVER.requests - before == 1,
    )
    for label, address in (
        ("the cloud-metadata address", "http://169.254.169.254"),
        ("a link-local address", "http://169.254.10.10:8200"),
    ):
        out = _outcome(
            partial(
                smi.resolve_secret_ref,
                ref,
                config=smi.OpenBaoConfig(address=address, token="t"),
            )
        )
        check(
            cid,
            f"no boundary: {label} is refused by the guard, typed and content-free ({out!r})",
            type(out) is smi.SecretBackendRefusedError
            and str(out) == "secret backend is not permitted by the connection policy"
            and "169.254" not in str(out),
        )
    before = SERVER.requests
    with _ProcessBoundary("broken"):
        broken = _outcome(
            partial(
                smi.resolve_secret_ref,
                ref,
                config=smi.OpenBaoConfig(address=f"http://127.0.0.1:{PORT}", token="t"),
            )
        )
    check(
        cid,
        f"a configured boundary that does not load: the coded refusal, no request ({broken!r})",
        type(broken) is smi.SecretBackendRefusedError
        and str(broken) == "secret backend is not permitted by the private boundary"
        and SERVER.requests == before,
    )
    policy = smi.secret_backend_policy()
    check(
        cid,
        f"the no-boundary policy is the stated one ({policy})",
        policy.name == "secret-backend"
        and policy.allowed_schemes == frozenset({"http", "https"})
        and policy.allow_redirects is False
        and policy.max_redirects == 0
        and 8200 in (policy.allowed_ports or ())
        and {str(n) for n in policy.explicit_private_allowlist}
        == {"127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"},
    )


def test_health_range_and_helper() -> None:
    cid = "FTF-H027-P4C-B2-UNMAPPED"
    from packages.security import boundary_refusal
    from packages.security.outbound_guard import GuardedResponse, guarded_fetch

    def answering(status: int) -> Callable[..., GuardedResponse]:
        return lambda *_a, **_k: GuardedResponse(
            status=status, headers={}, body=b"", final_url=ENDPOINT
        )

    for status, expected in ((299, "healthy"), (300, "unhealthy")):
        out = crud.compute_health(
            deployment_mode="internal_service",
            approved_endpoint=ENDPOINT,
            policy=POLICY,
            fetch=answering(status),
            component_key="mlflow",
        )
        check(
            "FTF-H027-P4C-B2-REGISTRY",
            f"HTTP {status} is {expected}: only a 2xx answer is healthy ({out})",
            out == (expected, f"http_{status}"),
        )
    for key in ("MLflow", " mlflow", "MLFLOW", "mlflow "):
        check(
            cid,
            f"component key {key!r} is matched exactly: a variant is unmapped, never MLflow's",
            crud.component_health_fetch(key) is crud._unmapped_health_fetch,
        )
    check(
        "FTF-H027-P4C-B2-REGISTRY",
        "component key 'mlflow' maps to the registry fetcher",
        crud.component_health_fetch("mlflow") is crud._registry_health_fetch,
    )
    variant = crud.compute_health(
        deployment_mode="Worker_Package",
        approved_endpoint=ENDPOINT,
        policy=POLICY,
        fetch=answering(200),
        component_key="mlflow",
    )
    check(
        cid,
        f"only the exact 'worker_package' mode skips the probe ({variant})",
        variant == ("healthy", "http_200"),
    )
    with _ProcessBoundary(None):
        plain = boundary_refusal.unless_boundary_enforced(crud.ComponentBindingNotPermittedError)
    check(
        cid,
        "the refusing helper hands back the FTF-H006 guard when no boundary is configured",
        plain is guarded_fetch,
    )
    for label, boundary in (("enforced", _boundary()), ("configured but not loadable", "broken")):
        with _ProcessBoundary(boundary):
            events_before = len(pb.refusal_events())
            out = _outcome(
                partial(
                    boundary_refusal.unless_boundary_enforced,
                    crud.ComponentBindingNotPermittedError,
                )
            )
            events = pb.refusal_events()[events_before:]
        check(
            cid,
            f"the refusing helper, boundary {label}: raises the caller's refusal, recorded, and "
            f"hands back no transport ({out!r}, {events})",
            _refused(out)
            and events
            == _MANIFEST_INVALID * (boundary == "broken")
            + (("unknown", "component_not_permitted_by_private_boundary"),),
        )


def test_route() -> None:
    cid = "FTF-H027-P4C-B2-ROUTE"
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    admin = AuthenticatedPrincipal(issuer="https://issuer.example", subject="admin-1")

    raised: dict[str, Exception] = {"value": crud.ComponentBindingNotPermittedError()}

    def refuse(*_a: object, **_k: object) -> Any:
        raise raised["value"]

    @contextlib.contextmanager
    def no_session(*_a: object, **_k: object) -> Any:
        yield None

    saved = {
        n: getattr(routes, n) for n in ("validate_component_binding", "tenant_scoped_session_for")
    }
    routes.validate_component_binding = refuse
    routes.tenant_scoped_session_for = no_session
    try:
        no_factory: Any = None  # the session is never opened: validation is replaced
        app = FastAPI()
        app.include_router(
            routes.build_component_binding_router(
                no_factory,
                principal_resolver=lambda _r: admin,
                role_lookup=lambda _i, _s, _o: Role.ORGANIZATION_ADMIN,
            )
        )
        path = f"/api/v1/organizations/{uuid.uuid4()}/component-bindings/{uuid.uuid4()}/validate"
        response = TestClient(app).post(path)
        raised["value"] = crud.ComponentBindingNotFoundError("missing")
        missing = TestClient(app).post(path)
    finally:
        for name, value in saved.items():
            setattr(routes, name, value)
    check(
        cid,
        f"the validate route still answers a missing binding with 404 ({missing.status_code})",
        missing.status_code == 404 and missing.json().get("detail") == "not_found",
    )
    check(
        cid,
        f"the validate route answers a refusal with 403 and its code ({response.status_code}, "
        f"{response.text[:120]})",
        response.status_code == 403
        and response.json().get("detail") == "component_not_permitted_by_private_boundary",
    )


# -- self-injected faults -----------------------------------------------------------------------

CRUD = ROOT / "apps" / "api" / "app" / "component_bindings" / "component_binding_crud.py"
ROUTES = ROOT / "apps" / "api" / "app" / "component_bindings" / "component_binding_routes.py"
SCHEMA = ROOT / "apps" / "api" / "app" / "component_bindings" / "component_binding_schema.py"
HELPER = ROOT / "packages" / "security" / "boundary_refusal.py"
SECRETS = ROOT / "packages" / "litellm_client" / "secret_manager_integration.py"

FAULTS: list[tuple[Path, str, str, str]] = [
    (
        SECRETS,
        "the no-boundary secret read left raw",
        r"(?s)        answer = guarded_fetch\(\n.*?\n        \)\n",
        "        import types as _types\n\n"
        "        with urllib.request.urlopen(request, timeout=timeout) as _raw:  # noqa: S310\n"
        "            answer = _types.SimpleNamespace(\n"
        "                status=_raw.status, headers=dict(_raw.headers), body=_raw.read()\n"
        "            )\n",
    ),
    (
        SECRETS,
        "a manifest that does not load escapes the secret read uncoded",
        r"        try:\n(            #[^\n]*\n)*"
        r"            boundary = runtime_private_boundary\(\)\n",
        "        boundary = runtime_private_boundary()\n        try:\n",
    ),
    (
        SECRETS,
        "link-local addresses allowlisted for the secret backend",
        r'    ipaddress\.ip_network\("fc00::/7"\),\n',
        '    ipaddress.ip_network("fc00::/7"),\n    ipaddress.ip_network("169.254.0.0/16"),\n',
    ),
    (
        SECRETS,
        "a guard refusal reported as an outage",
        r"    except OutboundPolicyError:\n        raise SecretBackendRefusedError\(",
        "    except ZeroDivisionError:\n        raise SecretBackendRefusedError(",
    ),
    (SCHEMA, "MLflow on the wrong surface", r'"mlflow": "registry"', '"mlflow": "data"'),
    (CRUD, "Argilla probe on another surface", r'surface="review"', 'surface="registry"'),
    (
        CRUD,
        "LiteLLM probe left raw",
        r'return pb\.guarded_fetch_in_boundary\(url, policy, surface="gateway", \*\*kwargs\)',
        "return guarded_fetch(url, policy, **kwargs)",
    ),
    (CRUD, "Temporal probe on another surface", r'surface="history"', 'surface="data"'),
    (
        HELPER,
        "the helper hands back the probe under an enforced boundary",
        r"    if enforced:\n",
        "    if False:\n",
    ),
    (
        CRUD,
        "the unmapped probe bypasses the helper",
        r"    return unless_boundary_enforced\(ComponentBindingNotPermittedError\)"
        r"\(url, policy, \*\*kwargs\)",
        "    from packages.security.outbound_guard import guarded_fetch as _g\n\n"
        "    return _g(url, policy, **kwargs)",
    ),
    (
        HELPER,
        "a helper boundary that does not load treated as none",
        r"enforced = True  # configured but not loadable",
        "enforced = False  # configured but not loadable",
    ),
    (
        HELPER,
        "an unmapped kind's refusal not recorded",
        r'        pb\._record_refusal\("unknown", refusal\)\n',
        "",
    ),
    (
        CRUD,
        "a boundary refusal recorded as unhealthy",
        r"        if boundary is not None:\n"
        r"            # Past the caller's own shape check, a denial under an enforced boundary is"
        r" the\n"
        r"            # boundary's \(it recorded its refusal event\)\.\n"
        r"            raise ComponentBindingNotPermittedError\(\) from None\n",
        "",
    ),
    (
        CRUD,
        "a manifest load failure escapes untyped",
        r"    except pb\.PrivacyBoundaryError:\n        # A configured boundary",
        "    except ZeroDivisionError:\n        # A configured boundary",
    ),
    (CRUD, "the binding's kind not passed", r"        component_key=binding\.component_key,\n", ""),
    (
        CRUD,
        "health state written before the probe",
        r"(?s)(    checked_at = _now\(\)\n)",
        r"\1    binding.health_result = 'unknown'\n",
    ),
    (
        CRUD,
        "the refusal names the endpoint",
        r'super\(\).__init__\("the component endpoint is not permitted by the private boundary"\)',
        'super().__init__("not permitted")',
    ),
    (
        ROUTES,
        "the route reports the refusal as a server error",
        r"status_code=403, detail=exc\.code",
        "status_code=502, detail=str(exc)",
    ),
]


def run_faults() -> None:
    originals = {path: path.read_text(encoding="utf-8") for path, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement, originals[path], count=1)
            check("FTF-H027-P4C-B2-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4CB2_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P4C-B2-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            path.write_text(text, encoding="utf-8")
    for path, text in originals.items():
        check(
            "FTF-H027-P4C-B2-FAULT",
            f"restored byte-identical: {path.name}",
            path.read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    socket.setdefaulttimeout(30)
    test_surfaces()
    test_unmapped()
    test_state()
    test_vllm_route()
    test_route()
    test_health_range_and_helper()
    test_secret_backend_guard()
    if (
        os.environ.get("FTFH027P4CB2_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-B2: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-B2: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
