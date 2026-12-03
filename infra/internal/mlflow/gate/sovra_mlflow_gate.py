"""FTF-R008-P1-F2 -- the deployment's default-deny layer in front of every MLflow route.

MLflow's surface is MLflow's, and it grows with every release (3.18 added an AI Gateway with its
own credential store beside LiteLLM). So the placement does not close MLflow route by route: this
module is the outermost layer of the MLflow server process, in front of MLflow's FastAPI app and
the Flask app it mounts, and admits a request only when its (method, route) is in the pinned
policy (route-policy.json) for the caller's identity:

  * `factory` routes: exactly what the Factory's own client calls
    (packages/integrations/mlflow/client.py; the placement proof pins the list against it);
  * `admin` routes: what an operator needs for MLflow's UI and API;
  * `deny` routes: denied to everyone (the AI Gateway and its proxy, scorers, GenAI evaluation,
    prompt optimisation, the assistant, MCP and skill registries, jobs, webhooks, the demo).

A route the policy does not name -- one a new MLflow release adds -- is denied: an upgrade adds
nothing by default, and the placement proof fails until the route is classified.

Identity is the HTTP Basic user name; MLflow's own basic-auth app, behind this layer, still checks
the password and its per-experiment permissions. No credential: 401 (only /health is open). Any
other user name than the two the deployment declares: 403.

Parameter rules for a non-admin caller on the allowed writes:
  * model-versions/create: `source` must be under one of the deployment's declared Factory
    source prefixes (never MLflow's own artifact store), or be the artifact URI -- or a path
    below it -- of the `run_id` given in the same request, which the caller can read (checked
    through MLflow itself, as the caller). A logged-model reference (`model_id`) is refused.
    Anything else is 400: an attacker-owned model version cannot point into another
    experiment's artifacts.
  * experiments/create: an `artifact_location` is refused (400).

Registered as the `sovra-gate` MLflow app (`mlflow server --app-name sovra-gate`) through the
entry-point metadata next to this file; no package is installed and MLflow is not modified.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

POLICY_FILE = Path(__file__).with_name("route-policy.json")
CLASSES = ("factory", "admin", "deny")
GATE_HEADER = b"x-sovra-gate"
MAX_BODY = 1024 * 1024
MODEL_VERSION_CREATE = ("POST", "/api/2.0/mlflow/model-versions/create")
EXPERIMENT_CREATE = ("POST", "/api/2.0/mlflow/experiments/create")
# Sources that point into MLflow's own artifact store or resolve through MLflow (refused for a
# non-admin unless they are the given run's own artifact URI).
_MLFLOW_STORE = ("mlflow-artifacts:", "runs:", "models:", "file:", "s3://mlflow-artifacts")


def fastapi_rule(path: str) -> str:
    """A FastAPI/Starlette path in werkzeug's rule syntax (the policy's one spelling)."""
    path = re.sub(r"\{(\w+):path\}", r"<path:\1>", path)
    return re.sub(r"\{(\w+)\}", r"<\1>", path)


def served_routes(flask_app: Any, asgi_app: Any) -> set[tuple[str, str]]:
    """Every (method, rule) the server answers: the Flask app's rules and the native FastAPI
    routes (which answer before Flask), FastAPI paths in werkzeug syntax."""
    found: set[tuple[str, str]] = set()
    for rule in flask_app.url_map.iter_rules():
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            found.add((method, rule.rule))

    def walk(items: Iterable[Any], prefix: str) -> Iterable[tuple[str, set[str]]]:
        for item in items:
            methods = getattr(item, "methods", None)
            path = getattr(item, "path", None)
            if methods and path:
                yield prefix + path, set(methods)
            sub = getattr(item, "original_router", None)
            if sub is not None:
                context = getattr(item, "include_context", None)
                yield from walk(sub.routes, prefix + (getattr(context, "prefix", "") or ""))

    seen = 0
    for path, methods in walk(asgi_app.routes, ""):
        seen += 1
        for method in methods - {"HEAD", "OPTIONS"}:
            found.add((method, fastapi_rule(path)))
    if not seen:
        raise RuntimeError("no native ASGI route enumerated: the walk no longer fits this MLflow")
    return found


class Policy:
    """The pinned (method, rule) -> class table, matched with werkzeug (Flask's own router)."""

    def __init__(self, table: dict[str, list[list[str]]]) -> None:
        from werkzeug.routing import Map, Rule

        self.classes: dict[tuple[str, str], str] = {}
        rules = []
        for cls in CLASSES:
            for method, rule in table.get(cls, []):
                key = (method, rule)
                if key in self.classes:
                    raise ValueError(f"route classified twice: {method} {rule}")
                self.classes[key] = cls
                rules.append(Rule(rule, methods=[method], endpoint=f"{method} {rule}"))
        self._map = Map(rules, strict_slashes=False, merge_slashes=False)

    @classmethod
    def load(cls, path: Path = POLICY_FILE) -> Policy:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls({k: data[k] for k in CLASSES})

    def classify(self, method: str, path: str) -> tuple[str, str] | None:
        """(class, rule) for a request, or None when no pinned route matches it."""
        from werkzeug.exceptions import HTTPException
        from werkzeug.routing import RequestRedirect

        lookup = "GET" if method == "HEAD" else method
        try:
            endpoint, _ = self._map.bind("gate").match(path, method=lookup)
        except (HTTPException, RequestRedirect):
            return None
        m, rule = str(endpoint).split(" ", 1)
        return self.classes[(m, rule)], rule


def _basic_user(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    for name, value in headers:
        if name.lower() == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() != "basic":
                return None
            try:
                decoded = base64.b64decode(token.strip(), validate=True).decode()
                user, sep, _pw = decoded.partition(":")
            except (binascii.Error, UnicodeDecodeError):
                return None
            return user if sep and user else None
    return None


async def _reply(send: Send, status: int, code: str, message: str, gate: bytes) -> None:
    body = json.dumps({"error_code": code, "message": message}).encode()
    headers = [(b"content-type", b"application/json"), (GATE_HEADER, gate)]
    if status == 401:
        headers.append((b"www-authenticate", b'Basic realm="mlflow"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class SovraGate:
    """The ASGI layer. Every request is classified before MLflow sees it."""

    def __init__(
        self,
        app: ASGIApp,
        policy: Policy,
        *,
        factory_user: str,
        admin_user: str,
        source_prefixes: tuple[str, ...],
    ) -> None:
        for prefix in source_prefixes:
            if not prefix or prefix.lower().startswith(_MLFLOW_STORE) or "://" not in prefix:
                raise ValueError("a Factory source prefix may not name MLflow's own store")
        if not factory_user or not admin_user or factory_user == admin_user:
            raise ValueError("the factory and admin user names must be set and different")
        self.app = app
        self.policy = policy
        self.factory_user = factory_user
        self.admin_user = admin_user
        self.source_prefixes = source_prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # No websocket route is in the policy.
            await send({"type": "websocket.close", "code": 1008})
            return
        method, path = scope["method"], scope["path"]
        if path == "/health" and method in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        user = _basic_user(scope.get("headers") or [])
        if user is None:
            await _reply(send, 401, "UNAUTHENTICATED", "credentials required", b"unauthenticated")
            return
        match = self.policy.classify(method, path)
        cls = match[0] if match else None
        allowed = (cls == "factory" and user in (self.factory_user, self.admin_user)) or (
            cls == "admin" and user == self.admin_user
        )
        if not allowed:
            await _reply(send, 403, "PERMISSION_DENIED", "route not permitted", b"denied")
            return
        assert match is not None
        key = (method, match[1])
        if user == self.admin_user or key not in (MODEL_VERSION_CREATE, EXPERIMENT_CREATE):
            await self.app(scope, receive, send)
            return
        body = await _read_body(receive)
        if body is None:
            await _reply(send, 413, "INVALID_PARAMETER_VALUE", "body too large", b"refused")
            return
        refusal = await self._refusal(key, body, scope)
        if refusal:
            await _reply(send, 400, "INVALID_PARAMETER_VALUE", refusal, b"refused")
            return
        await self.app(scope, _replay(body), send)

    async def _refusal(self, key: tuple[str, str], body: bytes, scope: Scope) -> str | None:
        try:
            request = json.loads(body or b"{}")
        except ValueError:
            return "body is not JSON"
        if not isinstance(request, dict):
            return "body is not a JSON object"
        if key == EXPERIMENT_CREATE:
            if request.get("artifact_location"):
                return "artifact_location is not permitted"
            return None
        if request.get("model_id"):
            return "a logged-model reference is not permitted"
        source = request.get("source")
        if not isinstance(source, str) or not source or ".." in source:
            return "source is not permitted"
        if source.startswith(self.source_prefixes):
            return None
        run_id = request.get("run_id")
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            return "source is not permitted"
        uri = await self._readable_run_uri(run_id, scope)
        if uri and (source == uri or source.startswith(uri.rstrip("/") + "/")):
            return None
        return "source is not permitted"

    async def _readable_run_uri(self, run_id: str, scope: Scope) -> str | None:
        """The run's artifact URI if the caller can read the run, asked of MLflow as the caller."""
        keep = {b"authorization", b"host"}
        sub = {
            **scope,
            "method": "GET",
            "path": "/api/2.0/mlflow/runs/get",
            "raw_path": b"/api/2.0/mlflow/runs/get",
            "query_string": urlencode({"run_id": run_id}).encode(),
            "headers": [(k, v) for k, v in scope.get("headers") or [] if k.lower() in keep],
        }
        status: dict[str, Any] = {"code": 0}
        chunks: list[bytes] = []

        async def collect(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        await self.app(sub, _replay(b""), collect)
        if status["code"] != 200:
            return None
        try:
            uri = json.loads(b"".join(chunks))["run"]["info"]["artifact_uri"]
        except (ValueError, KeyError, TypeError):
            return None
        return uri if isinstance(uri, str) and uri else None


async def _read_body(receive: Receive) -> bytes | None:
    body = b""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return body
        body += message.get("body", b"")
        if len(body) > MAX_BODY:
            return None
        if not message.get("more_body"):
            return body


def _replay(body: bytes) -> Receive:
    sent = {"done": False}

    async def receive() -> Message:
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


def _setting(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} must be set")
    return value


def create_app() -> SovraGate:
    """The `sovra-gate` MLflow app: MLflow's basic-auth app behind the gate."""
    from mlflow.server.auth import create_app as basic_auth_app

    inner = basic_auth_app()
    prefixes = tuple(p for p in _setting("SOVRA_MLFLOW_FACTORY_SOURCE_PREFIXES").split(",") if p)
    return SovraGate(
        inner,
        Policy.load(),
        factory_user=_setting("SOVRA_MLFLOW_FACTORY_USER"),
        admin_user=_setting("SOVRA_MLFLOW_ADMIN_USER"),
        source_prefixes=prefixes,
    )
