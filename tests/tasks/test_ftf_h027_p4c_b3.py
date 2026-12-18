#!/usr/bin/env python3
"""FTF-H027-P4c-B3 -- component health of declared plain-http components, under the product's
own health policy.

Control-plane ruling (2026-12-03 08:36Z), points (a) to (c):

  (a) plain http is admitted only for a destination that an ENFORCED boundary declares on the
      component kind's own surface (exact scheme, host and port); with no boundary the health
      policy stays https-only, unchanged; a declared endpoint on another surface, an undeclared
      one, userinfo, a redirect and a name resolving outside its declared network stay refused.
      Under an enforced boundary the http decision for a mapped kind is the boundary's, so an
      undeclared http endpoint (or one declared only on another surface) is the boundary's
      refusal with its event -- the outcome ruling point (d) requires live when an operator
      removes a component's surface entry
  (b) a denial by the caller's own policy (scheme, port, shape) is its own result -- ("unhealthy",
      "destination_denied"), as FTF-R002 has always reported it with no boundary -- and is never
      "not permitted by the private boundary"; it records no boundary refusal event (it is the
      binding's configuration, not a destination the boundary refused, and FTF-0909 counts
      boundary refusals); a boundary refusal keeps its typed refusal and its event
  (c) "enforced" is decided once, from the loaded boundary (`runtime_private_boundary()`)

Against a real local stand-in HTTP server, the real boundary module and the product's own
`default_component_health_policy()`. Criterion ids FTF-H027-P4C-B3-HTTP, -DENIAL, -ENFORCED.
Self-injected faults (FAULTS) must each turn it RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p4c_b3.py
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402

import app.component_bindings.component_binding_crud as crud  # noqa: E402
import app.component_bindings.component_binding_schema as schema  # noqa: E402

FAILURES: list[str] = []
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")
CRUD = ROOT / "apps" / "api" / "app" / "component_bindings" / "component_binding_crud.py"
SCHEMA = ROOT / "apps" / "api" / "app" / "component_bindings" / "component_binding_schema.py"


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


class _Server:
    requests = 0
    paths: list[str]


def _stand_in() -> tuple[int, _Server]:
    state = _Server()
    state.paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            state.requests += 1
            state.paths.append(self.path)
            if self.path.startswith("/redir"):
                self.send_response(302)
                # /redir-out points at another destination (a public documentation address).
                out = self.path.startswith("/redir-out")
                self.send_header("Location", "http://203.0.113.9:80/x" if out else "/health")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


PORT, SERVER = _stand_in()
URL = f"http://127.0.0.1:{PORT}/health"
EP = {
    "name": "comp",
    "scheme": "http",
    "host": "127.0.0.1",
    "port": PORT,
    "network": "127.0.0.1/32",
}
KINDS = {"mlflow": "registry", "argilla": "review", "litellm": "gateway", "temporal": "history"}
PB = ROOT / "packages" / "security" / "privacy_boundary.py"
MANIFEST = ROOT / "infra" / "internal" / "boundary.json"


def _boundary(**surfaces_in: list[dict[str, Any]]) -> pb.PrivateBoundary:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c-b3",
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


def _probe(kind: str, url: str, boundary: Any) -> tuple[Any, int, tuple[tuple[str, str], ...]]:
    """(outcome, requests reaching the stand-in, refusal events) of the product's health check
    under the product's own default policy."""
    before = SERVER.requests
    with _ProcessBoundary(boundary):
        events_before = len(pb.refusal_events())
        out = _outcome(
            partial(
                crud.compute_health,
                deployment_mode="internal_service",
                approved_endpoint=url,
                policy=crud.default_component_health_policy(),
                component_key=kind,
            )
        )
        events = pb.refusal_events()[events_before:]
    return out, SERVER.requests - before, events


def _refused(out: Any) -> bool:
    return (
        type(out) is crud.ComponentBindingNotPermittedError
        and out.code == "component_not_permitted_by_private_boundary"
    )


def test_http() -> None:
    cid = "FTF-H027-P4C-B3-HTTP"
    for kind, surface in KINDS.items():
        other = next(s for s in KINDS.values() if s != surface)
        out, reached, events = _probe(kind, URL, _boundary(**{surface: [EP]}))
        check(
            cid,
            f"{kind}: http declared on {surface}, enforced -> healthy, reached once, no event "
            f"({out!r}, {reached}, {events})",
            out == ("healthy", "http_200") and reached == 1 and events == (),
        )
        out, reached, events = _probe(kind, URL, _boundary(**{other: [EP]}))
        check(
            cid,
            f"{kind}: http declared only on {other} -> the boundary's refusal, not reached, one "
            f"event on {surface} ({out!r}, {reached}, {events})",
            _refused(out)
            and reached == 0
            and events == ((surface, "security_profile_route_blocked"),),
        )
        out, reached, events = _probe(kind, URL, _boundary())
        check(
            cid,
            f"{kind}: http undeclared -> the boundary's refusal, not reached, one event on "
            f"{surface} ({out!r}, {reached}, {events})",
            _refused(out)
            and reached == 0
            and events == ((surface, "security_profile_route_blocked"),),
        )
        out, reached, events = _probe(kind, URL, None)
        check(
            cid,
            f"{kind}: no boundary -> https-only, unchanged: http denied ({out!r}, {reached})",
            out == ("unhealthy", "destination_denied") and reached == 0,
        )
        userinfo = f"http://user@127.0.0.1:{PORT}/health"
        out, reached, events = _probe(kind, userinfo, _boundary(**{surface: [EP]}))
        check(
            cid,
            f"{kind}: declared http with userinfo -> refused by its shape, not reached "
            f"({out!r}, {reached})",
            out == ("unhealthy", "destination_denied") and reached == 0,
        )
        redirect = f"http://127.0.0.1:{PORT}/redir"
        out, reached, events = _probe(kind, redirect, _boundary(**{surface: [EP]}))
        check(
            cid,
            f"{kind}: a redirect from a declared http endpoint is not followed ({out!r}, "
            f"{reached})",
            out == ("unhealthy", "http_302") and reached == 1,
        )
        out, reached, events = _probe(
            kind, f"http://127.0.0.1:{PORT}/redir-out", _boundary(**{surface: [EP]})
        )
        check(
            cid,
            f"{kind}: a redirect to another destination is not followed, no event ({out!r}, "
            f"{reached}, {events})",
            out == ("unhealthy", "http_302") and reached == 1 and events == (),
        )
        # The match is exact on the scheme too, both ways: never dialled, the boundary's refusal.
        for declared, url in (
            ("https", URL),
            ("http", f"https://127.0.0.1:{PORT}/health"),
        ):
            out, reached, events = _probe(
                kind, url, _boundary(**{surface: [dict(EP, scheme=declared)]})
            )
            check(
                cid,
                f"{kind}: declared {declared} on {surface}, probed as {url.split(':')[0]} -> the "
                f"boundary's refusal with its event, never dialled ({out!r}, {reached}, {events})",
                _refused(out)
                and reached == 0
                and events == ((surface, "security_profile_route_blocked"),),
            )
        # A declared name whose resolution falls outside its declared network: the boundary's
        # refusal, with its event, never a reach.
        named = {
            "name": "comp",
            "scheme": "http",
            "host": "localhost",
            "port": PORT,
            "network": "10.231.0.0/24",
        }
        out, reached, events = _probe(
            kind, f"http://localhost:{PORT}/health", _boundary(**{surface: [named]})
        )
        check(
            cid,
            f"{kind}: a declared name resolving outside its network -> the boundary's refusal "
            f"with one event on {surface} ({out!r}, {reached}, {events})",
            _refused(out) and reached == 0 and len(events) == 1 and events[0][0] == surface,
        )


def test_denial() -> None:
    cid = "FTF-H027-P4C-B3-DENIAL"
    https_ep = dict(EP, scheme="https")
    https_url = f"https://127.0.0.1:{PORT}/health"
    # An https endpoint declared only on another surface: past the caller's own policy, the
    # boundary refuses it, typed, with its event (the certified P4c-B2 behaviour, kept).
    out, reached, events = _probe("mlflow", https_url, _boundary(review=[https_ep]))
    check(
        cid,
        f"https declared on another surface -> the boundary's refusal, one registry event "
        f"({out!r}, {reached}, {events})",
        _refused(out)
        and reached == 0
        and events == (("registry", "security_profile_route_blocked"),),
    )
    # A caller-policy denial is never labelled a boundary refusal.
    for label, url in (
        ("a port the policy refuses", "https://127.0.0.1:0/health"),
        ("userinfo the policy refuses", f"https://user@127.0.0.1:{PORT}/health"),
    ):
        out, reached, events = _probe("mlflow", url, _boundary(registry=[EP]))
        check(
            cid,
            f"{label}, boundary enforced -> ('unhealthy', 'destination_denied'), no boundary "
            f"event ({out!r}, {events})",
            out == ("unhealthy", "destination_denied") and events == () and reached == 0,
        )


def test_enforced() -> None:
    cid = "FTF-H027-P4C-B3-ENFORCED"
    out, reached, events = _probe("mlflow", URL, "broken")
    check(
        cid,
        f"a configured boundary that does not load -> refused before any transport, one event "
        f"on registry ({out!r}, {reached}, {events})",
        _refused(out)
        and reached == 0
        # FTF-H027-P3c-2: first the load point's own event, then the caller's refusal.
        and events
        == (
            ("unknown", "boundary_manifest_invalid"),
            ("registry", "component_not_permitted_by_private_boundary"),
        ),
    )
    out, reached, events = _probe("vllm", URL, "broken")
    check(
        cid,
        f"an unmapped kind with a broken boundary -> refused, event on unknown ({out!r}, {events})",
        _refused(out)
        and events
        == (
            ("unknown", "boundary_manifest_invalid"),
            ("unknown", "component_not_permitted_by_private_boundary"),
        ),
    )
    # The decision follows the loaded boundary, not the variable: with the variable present but
    # the process's loaded boundary declaring the endpoint, http is admitted.
    with _ProcessBoundary(_boundary(registry=[EP])):
        policy = crud.health_policy_for(
            crud.default_component_health_policy(), "mlflow", pb.runtime_private_boundary()
        )
    check(
        cid,
        "the admitted policy adds http and nothing else",
        policy.allowed_schemes == frozenset({"https", "http"})
        and policy.allow_redirects is False
        and policy.allowed_ports == crud.default_component_health_policy().allowed_ports,
    )
    plain = crud.health_policy_for(crud.default_component_health_policy(), "mlflow", None)
    check(
        cid,
        "with no boundary the policy is returned unchanged",
        plain == crud.default_component_health_policy(),
    )
    for kind in ("vllm", None, 7):
        got = crud.health_policy_for(
            crud.default_component_health_policy(), kind, _boundary(registry=[EP])
        )
        check(
            cid,
            f"an unmapped kind {kind!r} is never widened",
            got == crud.default_component_health_policy(),
        )
    text = CRUD.read_text(encoding="utf-8")
    check(
        cid,
        "the health path no longer decides enforcement from the variable's presence",
        "BOUNDARY_ENV_VAR in os.environ" not in text,
    )


def _write(kind: str, endpoint: str, boundary: Any) -> Any:
    """The write path's outcome: a new binding object, exactly as create builds one."""
    with _ProcessBoundary(boundary):
        return _outcome(
            partial(
                schema.ComponentBinding,
                organization_id=uuid.uuid4(),
                component_key=kind,
                deployment_mode="existing_gateway" if kind == "litellm" else "internal_service",
                approved_endpoint=endpoint,
                security_zone_scope="org-default",
                network_policy_identity=f"{kind}-net-policy",
                compatibility_lock_reference=kind,
            )
        )


def _not_declared(out: Any) -> bool:
    return (
        type(out) is schema.ComponentEndpointNotDeclaredError
        and out.code == "approved_endpoint_http_not_declared"
        and str(out)
        == "an http endpoint must be declared on the component's surface of the enforced "
        "private boundary"
        and "127.0.0.1" not in str(out)
    )


def test_write() -> None:
    cid = "FTF-H027-P4C-B3-WRITE"
    http = f"http://127.0.0.1:{PORT}"
    for kind, surface in KINDS.items():
        other = next(s for s in KINDS.values() if s != surface)
        out = _write(kind, http, _boundary(**{surface: [EP]}))
        check(
            cid,
            f"{kind}: http declared on {surface}, enforced -> stored ({out!r})",
            isinstance(out, schema.ComponentBinding) and out.approved_endpoint == http,
        )
        for label, boundary in (
            (f"declared only on {other}", _boundary(**{other: [EP]})),
            ("undeclared", _boundary()),
            ("a configured boundary that does not load", "broken"),
        ):
            out = _write(kind, http, boundary)
            check(
                cid,
                f"{kind}: http {label} -> refused at write time, typed ({out!r})",
                _not_declared(out),
            )
        out = _write(kind, http, None)
        check(
            cid,
            f"{kind}: http with no boundary -> refused by the https-only rule, as before "
            f"({out!r})",
            type(out) is schema.ComponentBindingValidationError and "is not permitted" in str(out),
        )
        for suffix in ("/", "/api", "?x=1", "#frag"):
            https_out = _write(kind, f"https://127.0.0.1:{PORT}{suffix}", None)
            http_out = _write(kind, f"{http}{suffix}", _boundary(**{surface: [EP]}))
            check(
                cid,
                f"{kind}: {suffix!r} is judged for declared http exactly as for https "
                f"({https_out!r}, {http_out!r})",
                isinstance(https_out, schema.ComponentBinding)
                == isinstance(http_out, schema.ComponentBinding),
            )
        out = _write(kind, f"http://user@127.0.0.1:{PORT}", _boundary(**{surface: [EP]}))
        check(
            cid,
            f"{kind}: declared http with userinfo -> refused ({out!r})",
            isinstance(out, schema.ComponentBindingValidationError),
        )
    out = _write("mlflow", f"https://127.0.0.1:{PORT}", _boundary())
    check(
        cid,
        f"https under an enforced boundary is unchanged (stored) ({out!r})",
        isinstance(out, schema.ComponentBinding),
    )
    out = _write("temporal", "temporal.internal:7233", _boundary())
    check(
        cid,
        f"Temporal's bare host:port is unchanged ({out!r})",
        isinstance(out, schema.ComponentBinding),
    )
    out = _write("vllm", http, _boundary(registry=[EP]))
    check(cid, f"an unmapped kind's http is refused, typed ({out!r})", _not_declared(out))

    # update follows create: an edit to http is judged the same way, on the binding's own kind
    import unittest.mock

    for label, boundary, ok in (
        ("declared on registry", _boundary(registry=[EP]), True),
        ("declared only on review", _boundary(review=[EP]), False),
    ):
        stored = schema.ComponentBinding(
            organization_id=uuid.uuid4(),
            component_key="mlflow",
            deployment_mode="internal_service",
            approved_endpoint=f"https://127.0.0.1:{PORT}",
            security_zone_scope="org-default",
            network_policy_identity="mlflow-net-policy",
            compatibility_lock_reference="mlflow",
        )
        stored.row_version = 1
        with (
            unittest.mock.patch.object(crud, "_fetch_or_raise", return_value=stored),
            unittest.mock.patch.object(crud, "write_audit_event"),
            _ProcessBoundary(boundary),
        ):
            out = _outcome(
                partial(
                    crud.update_component_binding,
                    unittest.mock.MagicMock(),
                    unittest.mock.MagicMock(),
                    uuid.uuid4(),
                    expected_row_version=1,
                    approved_endpoint=http,
                    actor=crud.ActorInfo("user", "u", "r"),
                )
            )
        if ok:
            check(
                cid,
                f"update to http, {label} -> stored ({out!r})",
                out is stored and stored.approved_endpoint == http,
            )
        else:
            check(
                cid,
                f"update to http, {label} -> refused, the binding untouched ({out!r})",
                _not_declared(out) and stored.approved_endpoint == f"https://127.0.0.1:{PORT}",
            )
    # The version check still comes first: a stale row_version is a conflict, even for a
    # declared http endpoint, and the binding is untouched.
    stored = schema.ComponentBinding(
        organization_id=uuid.uuid4(),
        component_key="mlflow",
        deployment_mode="internal_service",
        approved_endpoint=f"https://127.0.0.1:{PORT}",
        security_zone_scope="org-default",
        network_policy_identity="mlflow-net-policy",
        compatibility_lock_reference="mlflow",
    )
    stored.row_version = 2
    with (
        unittest.mock.patch.object(crud, "_fetch_or_raise", return_value=stored),
        unittest.mock.patch.object(crud, "write_audit_event"),
        _ProcessBoundary(_boundary(registry=[EP])),
    ):
        out = _outcome(
            partial(
                crud.update_component_binding,
                unittest.mock.MagicMock(),
                unittest.mock.MagicMock(),
                uuid.uuid4(),
                expected_row_version=1,
                approved_endpoint=http,
                actor=crud.ActorInfo("user", "u", "r"),
            )
        )
    check(
        cid,
        f"update with a stale row_version -> a version conflict, the binding untouched ({out!r})",
        type(out) is crud.ComponentBindingVersionConflictError
        and stored.approved_endpoint == f"https://127.0.0.1:{PORT}",
    )


def _update(stored: Any, **kwargs: Any) -> Any:
    import unittest.mock

    with (
        unittest.mock.patch.object(crud, "_fetch_or_raise", return_value=stored),
        unittest.mock.patch.object(crud, "write_audit_event"),
    ):
        return _outcome(
            partial(
                crud.update_component_binding,
                unittest.mock.MagicMock(),
                unittest.mock.MagicMock(),
                uuid.uuid4(),
                actor=crud.ActorInfo("user", "u", "r"),
                **kwargs,
            )
        )


def test_write_unchanged() -> None:
    """The rest of the two functions this slice changed (update_component_binding and the
    endpoint/model validation), pinned here so the change cannot loosen them unseen."""
    cid = "FTF-H027-P4C-B3-WRITE"
    https = "https://registry.example.internal/health"
    err = schema.ComponentBindingValidationError

    def binding(mode: str | None = "internal_service", row_version: int = 1) -> Any:
        kw: dict[str, Any] = {"component_key": "mlflow"}
        if mode is not None:
            kw["deployment_mode"] = mode
        if mode != "worker_package":
            kw["approved_endpoint"] = https
        b = schema.ComponentBinding(**kw)
        b.row_version = row_version
        return b

    b = binding(row_version=3)
    out = _update(b, expected_row_version=2, secret_reference="openbao://sovra/mlflow-tracker")
    check(
        cid,
        f"update with a stale row_version -> conflict, untouched ({out!r})",
        type(out) is crud.ComponentBindingVersionConflictError
        and b.secret_reference is None
        and b.row_version == 3,
    )
    b = binding("worker_package")
    out = _update(b, expected_row_version=1, approved_endpoint=https)
    check(
        cid,
        f"update of a worker_package binding with an endpoint -> refused ({out!r})",
        type(out) is err and b.approved_endpoint is None,
    )
    b = binding(None)
    out = _update(b, expected_row_version=1, approved_endpoint=https + "2")
    check(
        cid,
        f"update of a binding with no mode loaded -> stored ({out!r})",
        out is b and b.approved_endpoint == https + "2",
    )
    b = binding()
    out = _update(b, expected_row_version=1, secret_reference="openbao://sovra/mlflow-tracker")
    check(
        cid,
        f"update of the secret reference alone -> stored, version bumped ({out!r})",
        out is b
        and b.secret_reference == "openbao://sovra/mlflow-tracker"
        and b.approved_endpoint == https
        and b.row_version == 2,
    )
    b = binding()
    out = _update(b, expected_row_version=1)
    check(
        cid,
        f"update with nothing to change -> refused ({out!r})",
        type(out) is err and b.row_version == 1,
    )

    v = schema.validate_approved_endpoint_or_none
    for bad in ("", 7):
        out = _outcome(partial(v, bad))
        check(cid, f"approved_endpoint {bad!r} -> refused ({out!r})", type(out) is err)
    base = "https://registry.example.internal/"
    longest = base + "a" * (schema.APPROVED_ENDPOINT_MAX_LENGTH - len(base))
    check(
        cid, "an endpoint at the length limit is admitted", _outcome(partial(v, longest)) == longest
    )
    out = _outcome(partial(v, longest + "a"))
    check(cid, f"an endpoint past the length limit -> refused ({out!r})", type(out) is err)

    for field in ("security_zone_scope", "network_policy_identity", "compatibility_lock_reference"):
        out = _outcome(
            partial(
                schema.ComponentBinding,
                component_key="mlflow",
                deployment_mode="internal_service",
                approved_endpoint=https,
                **{field: ""},
            )
        )
        check(cid, f"an empty {field} -> refused ({out!r})", type(out) is err)
    # Partial models (a field not given) take the same decisions as before, never a crash.
    for label, kw, ok in (
        ("no mode", {"component_key": "mlflow"}, True),
        ("no kind", {"deployment_mode": "internal_service", "approved_endpoint": https}, True),
        ("axolotl, no mode", {"component_key": "axolotl"}, False),
        ("litellm, no mode", {"component_key": "litellm"}, False),
    ):
        out = _outcome(partial(schema.ComponentBinding, **kw))
        check(
            cid,
            f"a model with {label} -> {'built' if ok else 'refused, typed'} ({out!r})",
            isinstance(out, schema.ComponentBinding) if ok else type(out) is err,
        )


def _history_schemes(path: Path) -> list[str]:
    """The schemes declared on `history` in one shipped manifest (JSON, YAML or a Helm template)."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return [str(e.get("scheme")) for e in json.loads(text)["surfaces"].get("history", [])]
    lines = text.splitlines()
    schemes: list[str] = []
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)history:(.*)$", line)
        if not m:
            continue
        indent = len(m.group(1))
        schemes += re.findall(r"scheme:\s*([^,}\s]+)", m.group(2))
        for nxt in lines[i + 1 :]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            schemes += re.findall(r"scheme:\s*([^,}\s]+)", nxt)
    return schemes


def test_pins() -> None:
    cid = "FTF-H027-P4C-B3-ENFORCED"
    # Temporal's bare host:port is unchanged: never probed over HTTP, with or without a boundary.
    for boundary in (None, _boundary(history=[EP])):
        out, reached, events = _probe("temporal", "temporal.internal:7233", boundary)
        check(
            cid,
            f"Temporal's bare host:port is not probed (boundary={boundary is not None}) "
            f"({out!r}, {reached}, {events})",
            out == ("unknown", "non_http_endpoint_not_probed") and reached == 0 and events == (),
        )
    # No shipped manifest declares plain http on `history`.
    listed = subprocess.run(
        ["git", "ls-files", "infra", "deploy", "charts"], cwd=ROOT, capture_output=True, text=True
    ).stdout.split()
    manifests = sorted(
        ROOT / f
        for f in listed
        if f.endswith((".json", ".yaml", ".yml"))
        and "boundary_id" in (ROOT / f).read_text(encoding="utf-8", errors="replace")
    )
    names = {m.relative_to(ROOT).as_posix() for m in manifests}
    check(
        cid,
        f"the shipped manifests are found ({sorted(names)})",
        {
            "infra/internal/boundary.json",
            "infra/internal/helm/templates/boundary.yaml",
            "infra/policies/private_data_plane.yaml",
        }
        <= names,
    )
    for manifest in manifests:
        schemes = _history_schemes(manifest)
        check(
            cid,
            f"{manifest.relative_to(ROOT)} declares no http on history ({schemes})",
            "http" not in schemes,
        )


FAULTS: list[tuple[Path, str, str, str]] = [
    (
        PB,
        "the boundary's match ignores the scheme",
        r"if \(endpoint\.scheme, endpoint\.host, endpoint\.port\) == parts:",
        "if (endpoint.host, endpoint.port) == parts[1:]:",
    ),
    (
        CRUD,
        "a redirect followed after the probe",
        r'    if 200 <= response\.status < 300:\n        return "healthy"',
        "    if 300 <= response.status < 400:\n"
        "        response = probe(\n"
        "            __import__('urllib.parse', fromlist=['u']).urljoin(\n"
        "                approved_endpoint, response.headers.get('Location', '')\n"
        "            ),\n"
        "            policy,\n"
        "            method='GET',\n"
        "            timeout=_HEALTH_CHECK_TIMEOUT_SECONDS,\n"
        "        )\n"
        '    if 200 <= response.status < 300:\n        return "healthy"',
    ),
    (
        CRUD,
        "http widened for an unmapped kind",
        r"if boundary is None or surface is None:",
        "if boundary is None:",
    ),
    (
        CRUD,
        "Temporal's bare host:port probed over HTTP",
        r"    if not is_http_endpoint\(approved_endpoint\):\n",
        "    if False:\n",
    ),
    (
        SCHEMA,
        "Temporal's bare host:port refused at write time",
        r"    if _HOST_PORT_PATTERN\.match\(value\):",
        "    if False:",
    ),
    (
        MANIFEST,
        "the compact manifest declares http on history",
        r'"history": \[',
        '"history": [\n      {"name": "temporal-http", "scheme": "http", "host": "temporal", '
        '"port": 7243, "network": "10.231.0.0/23"},',
    ),
    (
        SCHEMA,
        "write: http admitted with no boundary",
        r"    if boundary is None:\n        return False",
        "    if boundary is None:\n        return True",
    ),
    (
        SCHEMA,
        "write: http admitted when undeclared",
        r"if surface is None or pb\.classify_destination\(boundary, surface, value\)"
        r"\.endpoint is None:",
        "if surface is None:",
    ),
    (
        SCHEMA,
        "write: a broken boundary treated as none",
        r"    except pb\.PrivacyBoundaryError:\n"
        r"        raise ComponentEndpointNotDeclaredError\(\) from None",
        "    except pb.PrivacyBoundaryError:\n        return False",
    ),
    (
        CRUD,
        "update: the binding's kind not passed",
        r"approved_endpoint, binding\.component_key",
        "approved_endpoint",
    ),
    (
        CRUD,
        "the registry health probe dialled outside the boundary",
        r'return pb\.guarded_fetch_in_boundary\(url, policy, surface="registry", \*\*kwargs\)',
        "return __import__('packages.security.outbound_guard', fromlist=['g'])"
        ".guarded_fetch(url, policy, **kwargs)",
    ),
    (
        CRUD,
        "http admitted with no boundary",
        r"if boundary is None or surface is None:",
        "if surface is None:",
    ),
    (
        CRUD,
        "the caller-policy pre-check removed",
        r"        validate_url_shape\(approved_endpoint, policy\)\n",
        "        pass\n",
    ),
    (
        CRUD,
        "a boundary refusal reported as a policy denial",
        r"        if boundary is not None:\n            # Past",
        "        if False:\n            # Past",
    ),
    (
        CRUD,
        "a broken boundary's refusal not recorded",
        r"        pb\._record_refusal\(surface or \"unknown\", refusal\)\n",
        "",
    ),
    (
        CRUD,
        "the widened policy drops the caller's ports",
        r"replace\(policy, allowed_schemes=policy\.allowed_schemes \| \{\"http\"\}\)",
        'replace(policy, allowed_schemes=policy.allowed_schemes | {"http"}, '
        "allowed_ports=frozenset(range(1, 65536)) | {0})",
    ),
]


def run_faults() -> None:
    originals = {path: path.read_text(encoding="utf-8") for path, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement, originals[path], count=1)
            check("FTF-H027-P4C-B3-FAULT", f"fault pattern matches: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={
                        **os.environ,
                        "FTFH027P4CB3_SUITE_FAULT": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P4C-B3-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            path.write_text(text, encoding="utf-8")
    for path, text in originals.items():
        check(
            "FTF-H027-P4C-B3-FAULT",
            f"restored byte-identical: {path.name}",
            path.read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    socket.setdefaulttimeout(30)
    test_http()
    test_denial()
    test_enforced()
    test_write()
    test_write_unchanged()
    test_pins()
    if (
        os.environ.get("FTFH027P4CB3_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-B3: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-B3: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
