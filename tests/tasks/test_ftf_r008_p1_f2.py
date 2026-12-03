"""FTF-R008-P1-F2 -- the MLflow gate's decisions and the Factory client behind it.

G1-G6 drive infra/internal/mlflow/gate/sovra_mlflow_gate.py's ASGI layer directly, with a recording
inner app standing in for MLflow and a fixed classification standing in for the pinned policy (the
policy's own route matching, against the real MLflow 3.18.0 route table, is proven live by
tests/integration/test_internal_placement.py P04 and statically by its S16):
  G1 no credential (and a Bearer token, and a malformed Basic header) is 401 before MLflow;
     /health is open.
  G2 sovra-factory reaches only `factory` routes; the admin `factory` and `admin` routes; `deny`
     and unclassified routes are 403 for both; an undeclared user is 403 everywhere.
  G3 a non-admin model-version create is refused (400) unless its normalised source is in a
     Factory bucket (bucket-name prefix) or under the artifact URI of the given run, which MLflow
     (asked as the caller) says the caller can read; encoded, empty, `.`/`..` segments, a changed
     case, a query, a run link, a logged-model reference and every MLflow-store form are refused.
  G4 a non-admin experiment create with an artifact_location is refused; without one it passes,
     and the body MLflow receives is the one sent.
  G5 the admin's writes are not parameter-checked by the gate (MLflow's own rules apply).
  G6 a Factory bucket-name prefix that is empty, malformed, or covers, equals or is covered by
     MLflow's artifact bucket, no prefix at all, or equal user names refuse to start.
  G8 spelling and method variants: a lower- or mixed-case method is 403 before classification; on
     the two checked routes any body key outside the exact proto-name allowlist (a camelCase alias
     such as artifactLocation, runLink, modelId, runId, or an unknown key) is refused; a run_id is
     checked as readable even when the source is a Factory bucket.
  G9 a body over the 1 MiB cap is 413; a Basic credential with no colon is 401.
  G10 a websocket is closed (1008), never forwarded; /health is open only as exactly GET or HEAD
      /health (POST, a trailing slash, another name or case need a credential).
  G7 fail closed: an unreadable or malformed policy table (including a method outside the exact
     upper-case set), or a missing setting, stops the app
     factory (the server never answers, its health check fails).
C1-C3 drive packages/integrations/mlflow/client.py's ensure_registered_model against a scripted
server, because MLflow's auth app answers a missing registered model with a plain-text 403:
  C1 a 403 on the lookup leads to a create.
  C2 a create that finds the model already there is adopted only if the re-read succeeds;
     a model the caller cannot read is refused (MlflowPermissionDeniedError), never adopted.
  C3 any 403 (plain text from MLflow, PERMISSION_DENIED from the gate) is
     MlflowPermissionDeniedError; a 404 RESOURCE_DOES_NOT_EXIST is still MlflowNotFoundError.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import ipaddress
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from packages.integrations.mlflow.client import (  # noqa: E402
    MlflowClient,
    MlflowNotFoundError,
    MlflowPermissionDeniedError,
)
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "sovra_mlflow_gate", ROOT / "infra/internal/mlflow/gate/sovra_mlflow_gate.py"
)
assert _spec and _spec.loader
gate: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

FAILURES: list[str] = []
RUN = "a" * 32
OTHER_RUN = "b" * 32
RUN_URI = "mlflow-artifacts:/7/" + RUN + "/artifacts"


def check(tag: str, label: str, ok: object, detail: object = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {tag}: {label}" + ("" if ok else f" -- {detail}"))
    if not ok:
        FAILURES.append(f"{tag}: {label}")


class FakePolicy:
    TABLE = {
        ("GET", "/api/2.0/mlflow/runs/get"): "factory",
        ("POST", "/api/2.0/mlflow/model-versions/create"): "factory",
        ("POST", "/api/2.0/mlflow/experiments/create"): "factory",
        ("GET", "/api/2.0/mlflow/experiments/search"): "admin",
        ("POST", "/api/3.0/mlflow/gateway/secrets/create"): "deny",
    }

    def classify(self, method: str, path: str) -> tuple[str, str, str] | None:
        # Like werkzeug's Map, matching upper-cases the method; the rule's own method is returned.
        cls = self.TABLE.get((method.upper(), path))
        return (cls, path, method.upper()) if cls else None


class Inner:
    """MLflow stand-in: records what reaches it; runs/get answers by run id AND by who asks (the
    caller's own Basic credential must be forwarded: only sovra-factory may read RUN)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes]] = []
        self.readable = {RUN}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.calls.append((scope["method"], scope["path"], body))
        status, payload = 200, b"{}"
        if scope["path"] == "/api/2.0/mlflow/runs/get":
            query = scope["query_string"].decode()
            run_id = query.split("run_id=", 1)[-1] if "run_id=" in query else ""
            if not run_id:
                pass  # a plain pass-through call in G2
            elif run_id in self.readable and gate._basic_user(scope["headers"]) == "sovra-factory":
                payload = json.dumps({"run": {"info": {"artifact_uri": RUN_URI}}}).encode()
            else:
                status, payload = 403, b"Permission denied"
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": payload})


def basic(user: str) -> list[tuple[bytes, bytes]]:
    return [(b"authorization", b"Basic " + base64.b64encode(f"{user}:pw".encode()))]


def request(
    app: Any, method: str, path: str, headers: list[tuple[bytes, bytes]], body: Any = None
) -> tuple[int, str]:
    raw = json.dumps(body).encode() if body is not None else b""
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers,
    }
    sent = {"done": False}

    async def receive() -> dict[str, Any]:
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    out: dict[str, Any] = {"status": 0, "gate": ""}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
            for k, v in message.get("headers", []):
                if k == b"x-sovra-gate":
                    out["gate"] = v.decode()

    asyncio.run(app(scope, receive, send))
    return out["status"], out["gate"]


def make(inner: Inner) -> Any:
    return gate.SovraGate(
        inner,
        FakePolicy(),
        factory_user="sovra-factory",
        admin_user="sovra-admin",
        source_prefixes=("s3://sovra-",),
        artifact_root="s3://mlflow-artifacts",
    )


def g1_g2() -> None:
    inner = Inner()
    app = make(inner)
    path = "/api/2.0/mlflow/experiments/search"
    check(
        "G1",
        "no credential: 401 from the gate",
        request(app, "GET", path, []) == (401, "unauthenticated"),
    )
    check(
        "G1",
        "a Bearer token: 401",
        request(app, "GET", path, [(b"authorization", b"Bearer abc")]) == (401, "unauthenticated"),
    )
    check(
        "G1",
        "a malformed Basic header: 401",
        request(app, "GET", path, [(b"authorization", b"Basic !!!")]) == (401, "unauthenticated"),
    )
    check("G1", "/health is open", request(app, "GET", "/health", []) == (200, ""))
    check(
        "G1",
        "nothing refused reached MLflow",
        [c[1] for c in inner.calls] == ["/health"],
        inner.calls,
    )
    f, a = basic("sovra-factory"), basic("sovra-admin")
    cases = [
        ("factory route as factory", "GET", "/api/2.0/mlflow/runs/get", f, 200),
        ("admin route as factory", "GET", path, f, 403),
        ("admin route as admin", "GET", path, a, 200),
        ("factory route as admin", "GET", "/api/2.0/mlflow/runs/get", a, 200),
        ("denied route as factory", "POST", "/api/3.0/mlflow/gateway/secrets/create", f, 403),
        ("denied route as admin", "POST", "/api/3.0/mlflow/gateway/secrets/create", a, 403),
        ("unclassified route as admin", "GET", "/api/9.9/mlflow/new", a, 403),
        ("unclassified route as factory", "GET", "/api/9.9/mlflow/new", f, 403),
        (
            "an undeclared user on a factory route",
            "GET",
            "/api/2.0/mlflow/runs/get",
            basic("intruder"),
            403,
        ),
    ]
    for label, method, p, who, want in cases:
        status, tag = request(app, method, p, who, {} if method == "POST" else None)
        check("G2", label, status == want and (tag == "denied") == (want == 403), (status, tag))


def g3_g5() -> None:
    f, a = basic("sovra-factory"), basic("sovra-admin")
    mv = "/api/2.0/mlflow/model-versions/create"
    for label, body, want in (
        ("own bucket", {"name": "m", "source": "s3://sovra-training/m1"}, 200),
        (
            "under the given readable run",
            {"name": "m", "source": RUN_URI + "/model", "run_id": RUN},
            200,
        ),
        (
            "the given readable run's URI itself",
            {"name": "m", "source": RUN_URI, "run_id": RUN},
            200,
        ),
        (
            "a run the caller cannot read",
            {"name": "m", "source": RUN_URI, "run_id": OTHER_RUN},
            400,
        ),
        (
            "s3 form of MLflow's store",
            {"name": "m", "source": "s3://mlflow-artifacts/7/" + RUN, "run_id": RUN},
            400,
        ),
        ("runs:/", {"name": "m", "source": f"runs:/{RUN}/model", "run_id": RUN}, 400),
        ("models:/", {"name": "m", "source": "models:/x/1"}, 400),
        ("file:", {"name": "m", "source": "file:///etc"}, 400),
        ("a .. path", {"name": "m", "source": "s3://sovra-training/../mlflow-artifacts/x"}, 400),
        (
            "a logged-model reference",
            {"name": "m", "source": "s3://sovra-training/m", "model_id": "m-1"},
            400,
        ),
        ("no source", {"name": "m"}, 400),
        ("a run id that is not a run id", {"name": "m", "source": RUN_URI, "run_id": "../x"}, 400),
        ("a prefix lookalike", {"name": "m", "source": "s3://sovra2/x"}, 400),
        ("an encoded segment", {"name": "m", "source": "s3://sovra-training/%2e%2e/x"}, 400),
        ("an empty segment", {"name": "m", "source": "s3://sovra-training//x"}, 400),
        ("an empty key", {"name": "m", "source": "s3://sovra-training/"}, 400),
        (
            "a directory prefix (one trailing slash)",
            {"name": "m", "source": "s3://sovra-training/a/b/"},
            200,
        ),
        ("two trailing slashes", {"name": "m", "source": "s3://sovra-training/a//"}, 400),
        ("a dot segment", {"name": "m", "source": "s3://sovra-training/./x"}, 400),
        ("a case-changed scheme", {"name": "m", "source": "S3://sovra-training/x"}, 400),
        ("a case-changed bucket", {"name": "m", "source": "s3://Sovra-training/x"}, 400),
        ("a backslash", {"name": "m", "source": "s3://sovra-training/a\\b"}, 400),
        ("whitespace", {"name": "m", "source": "s3://sovra-training/a b"}, 400),
        ("a query", {"name": "m", "source": "s3://sovra-training/a?x=1"}, 400),
        (
            "a run link",
            {"name": "m", "source": "s3://sovra-training/m", "run_link": "http://x"},
            400,
        ),
        (
            "an empty segment below the run",
            {"name": "m", "source": RUN_URI + "//x", "run_id": RUN},
            400,
        ),
        ("a .. below the run", {"name": "m", "source": RUN_URI + "/../x", "run_id": RUN}, 400),
        (
            "a sibling of the run's URI",
            {"name": "m", "source": RUN_URI + "-other", "run_id": RUN},
            400,
        ),
    ):
        inner = Inner()
        status, tag = request(make(inner), "POST", mv, f, body)
        forwarded = [c for c in inner.calls if c[1] == mv]
        check(
            "G3",
            f"model-version source {label}: {want}",
            status == want
            and (bool(forwarded) == (want == 200))
            and (tag == "refused") == (want == 400),
            (status, tag, inner.calls),
        )
    inner = Inner()
    body = {"name": "e", "artifact_location": "s3://mlflow-artifacts/1"}
    check(
        "G4",
        "a non-admin artifact_location is refused",
        request(make(inner), "POST", "/api/2.0/mlflow/experiments/create", f, body)
        == (400, "refused")
        and not inner.calls,
    )
    inner = Inner()
    status, _ = request(make(inner), "POST", "/api/2.0/mlflow/experiments/create", f, {"name": "e"})
    check(
        "G4",
        "without one it passes with the body unchanged",
        status == 200 and inner.calls[-1][2] == json.dumps({"name": "e"}).encode(),
        inner.calls,
    )
    inner = Inner()
    status, _ = request(
        make(inner), "POST", mv, a, {"name": "m", "source": "s3://mlflow-artifacts/x"}
    )
    check("G5", "the admin's model-version create is left to MLflow", status == 200 and inner.calls)


def g6() -> None:
    for label, kwargs in (
        ("a prefix equal to MLflow's bucket", {"source_prefixes": ("s3://mlflow-artifacts",)}),
        ("a prefix covering MLflow's bucket", {"source_prefixes": ("s3://mlflow",)}),
        ("a prefix covered by MLflow's bucket", {"source_prefixes": ("s3://mlflow-artifacts-x",)}),
        ("a mlflow-artifacts: prefix", {"source_prefixes": ("mlflow-artifacts:/",)}),
        (
            "a path prefix instead of a bucket-name prefix",
            {"source_prefixes": ("s3://sovra-x/models/",)},
        ),
        ("an empty prefix", {"source_prefixes": ("",)}),
        ("no prefix", {"source_prefixes": ()}),
        ("an artifact root that is not s3://bucket", {"artifact_root": "mlflow-artifacts:/"}),
        ("equal user names", {"factory_user": "x", "admin_user": "x"}),
    ):
        args: dict[str, Any] = {
            "factory_user": "sovra-factory",
            "admin_user": "sovra-admin",
            "source_prefixes": ("s3://sovra-",),
            "artifact_root": "s3://mlflow-artifacts",
        }
        args.update(kwargs)
        try:
            gate.SovraGate(Inner(), FakePolicy(), **args)
            refused = False
        except ValueError:
            refused = True
        check("G6", f"{label} refuses to start", refused)


class Scripted:
    """A server answering each (method, path) from a script, recording the order."""

    def __init__(self, script: dict[tuple[str, str], list[tuple[int, str, bytes]]]) -> None:
        self.script = script
        self.seen: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                key = (self.command, self.path.split("?")[0])
                outer.seen.append(key)
                replies = outer.script.get(key) or [(500, "text/plain", b"unscripted")]
                status, ctype, body = replies.pop(0) if len(replies) > 1 else replies[0]
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _serve

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def client(self) -> MlflowClient:
        policy = ConnectionPolicy(
            name="scripted",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({self.port}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
        )
        return MlflowClient(
            f"http://127.0.0.1:{self.port}",
            policy,
            timeout=5,
            basic=("sovra-factory", "pw-0123456789"),
        )


GET = ("GET", "/api/2.0/mlflow/registered-models/get")
CREATE = ("POST", "/api/2.0/mlflow/registered-models/create")
PLAIN_403 = (403, "text/html", b"Permission denied")
OK = (200, "application/json", b'{"registered_model": {"name": "m"}}')
EXISTS = (400, "application/json", b'{"error_code": "RESOURCE_ALREADY_EXISTS", "message": "x"}')


def c1_c3() -> None:
    s = Scripted({GET: [PLAIN_403], CREATE: [OK]})
    err = None
    try:
        s.client().ensure_registered_model("m", {})
    except Exception as exc:  # noqa: BLE001
        err = exc
    check(
        "C1",
        "a 403 lookup leads to a create",
        err is None and s.seen == [GET, CREATE],
        (err, s.seen),
    )
    s = Scripted({GET: [PLAIN_403, OK], CREATE: [EXISTS]})
    err = None
    try:
        s.client().ensure_registered_model("m", {})
    except Exception as exc:  # noqa: BLE001
        err = exc
    check(
        "C2",
        "already there and now readable: adopted",
        err is None and s.seen == [GET, CREATE, GET],
        (err, s.seen),
    )
    s = Scripted({GET: [PLAIN_403], CREATE: [EXISTS]})
    err = None
    try:
        s.client().ensure_registered_model("m", {})
    except Exception as exc:  # noqa: BLE001
        err = exc
    check(
        "C2",
        "already there and not readable: refused, never adopted",
        isinstance(err, MlflowPermissionDeniedError) and s.seen == [GET, CREATE, GET],
        (type(err), s.seen),
    )
    gate_403 = (403, "application/json", b'{"error_code": "PERMISSION_DENIED", "message": "x"}')
    not_found = (
        404,
        "application/json",
        b'{"error_code": "RESOURCE_DOES_NOT_EXIST", "message": "x"}',
    )
    for label, reply, want in (
        ("a plain-text 403", PLAIN_403, MlflowPermissionDeniedError),
        ("the gate's 403", gate_403, MlflowPermissionDeniedError),
        ("a 404", not_found, MlflowNotFoundError),
    ):
        s = Scripted({("GET", "/api/2.0/mlflow/runs/get"): [reply]})
        err = None
        try:
            s.client().get_run(RUN)
        except Exception as exc:  # noqa: BLE001
            err = exc
        check("C3", f"{label} is {want.__name__}", type(err) is want, type(err))


def g7() -> None:
    """The middleware fails closed: a policy it cannot load stops the app factory."""
    import os
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        bad = Path(tmp) / "route-policy.json"
        lower = (
            '{"factory": [["post", "/api/2.0/mlflow/model-versions/create"]], "admin": [], '
            '"deny": []}'
        )
        options = '{"factory": [], "admin": [["OPTIONS", "/api/2.0/mlflow/runs/get"]], "deny": []}'
        twice = (
            '{"factory": [["GET", "/api/2.0/mlflow/runs/get"]], '
            '"admin": [["GET", "/api/2.0/mlflow/runs/get"]], "deny": []}'
        )
        for label, text in (
            ("an unparseable", "{not json"),
            ("a class-less", '{"factory": []}'),
            ("a lower-case method's", lower),
            ("an OPTIONS method's", options),
            ("a route classified twice", twice),
        ):
            bad.write_text(text, encoding="utf-8")
            try:
                gate.Policy.load(bad)
                loaded = True
            except (ValueError, KeyError):
                loaded = False
            check("G7", f"{label} policy table refuses to load", not loaded)
    # A valid table passes the table checks: it fails, if at all, only on building werkzeug's map
    # (not installed in this test environment), never with a ValueError about the table.
    valid = {
        "factory": [["POST", "/api/2.0/mlflow/model-versions/create"]],
        "admin": [["GET", "/api/2.0/mlflow/experiments/search"]],
        "deny": [["DELETE", "/api/2.0/mlflow/experiments/delete"]],
    }
    try:
        policy = gate.Policy(valid)
        outcome = "built" if len(policy.classes) == 3 else "incomplete"
    except ModuleNotFoundError:
        outcome = "built"
    except ValueError as exc:
        outcome = f"refused: {exc}"
    check("G7", "a valid upper-case table passes the table checks", outcome == "built", outcome)
    settings = {
        "SOVRA_MLFLOW_FACTORY_USER": "sovra-factory",
        "SOVRA_MLFLOW_ADMIN_USER": "sovra-admin",
        "SOVRA_MLFLOW_FACTORY_SOURCE_PREFIXES": "s3://sovra-",
        "SOVRA_MLFLOW_ARTIFACT_ROOT": "s3://mlflow-artifacts",
    }
    saved_env = {k: os.environ.get(k) for k in settings}
    saved = gate.POLICY_FILE
    try:
        os.environ.update(settings)
        gate.POLICY_FILE = Path("/nonexistent/route-policy.json")
        try:
            gate.create_app()
            reason = "started"
        except OSError:
            reason = "policy"
        except Exception as exc:  # noqa: BLE001
            reason = type(exc).__name__
        check(
            "G7",
            "a missing policy table stops the app factory before MLflow loads",
            reason == "policy",
            reason,
        )
        gate.POLICY_FILE = saved
        del os.environ["SOVRA_MLFLOW_ARTIFACT_ROOT"]
        try:
            gate.create_app()
            reason = "started"
        except RuntimeError as exc:
            reason = "setting" if "SOVRA_MLFLOW_ARTIFACT_ROOT" in str(exc) else str(exc)
        except Exception as exc:  # noqa: BLE001
            reason = type(exc).__name__
        check(
            "G7",
            "a missing gate setting stops the app factory before MLflow loads",
            reason == "setting",
            reason,
        )
    finally:
        gate.POLICY_FILE = saved
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def g8() -> None:
    f = basic("sovra-factory")
    mv = "/api/2.0/mlflow/model-versions/create"
    ex = "/api/2.0/mlflow/experiments/create"
    for label, method, path, body, want in (
        ("a lower-case post", "post", mv, {"name": "m", "source": RUN_URI}, (403, "denied")),
        (
            "a mixed-case Post",
            "Post",
            ex,
            {"name": "e", "artifact_location": "s3://mlflow-artifacts/1"},
            (403, "denied"),
        ),
        ("a lower-case get", "get", "/api/2.0/mlflow/runs/get", None, (403, "denied")),
        (
            "artifactLocation",
            "POST",
            ex,
            {"name": "e", "artifactLocation": "s3://mlflow-artifacts/1"},
            (400, "refused"),
        ),
        ("an unknown experiment key", "POST", ex, {"name": "e", "x": 1}, (400, "refused")),
        (
            "runLink",
            "POST",
            mv,
            {"name": "m", "source": "s3://sovra-training/m", "runLink": "http://x"},
            (400, "refused"),
        ),
        (
            "modelId",
            "POST",
            mv,
            {"name": "m", "source": "s3://sovra-training/m", "modelId": "m-1"},
            (400, "refused"),
        ),
        (
            "runId (an alias the gate would not check)",
            "POST",
            mv,
            {"name": "m", "source": RUN_URI, "runId": RUN},
            (400, "refused"),
        ),
        (
            "a Factory bucket with an unreadable run_id",
            "POST",
            mv,
            {"name": "m", "source": "s3://sovra-training/m", "run_id": OTHER_RUN},
            (400, "refused"),
        ),
        (
            "a Factory bucket with a malformed run_id",
            "POST",
            mv,
            {"name": "m", "source": "s3://sovra-training/m", "run_id": "x"},
            (400, "refused"),
        ),
        (
            "a Factory bucket with a readable run_id",
            "POST",
            mv,
            {"name": "m", "source": "s3://sovra-training/m", "run_id": RUN, "tags": []},
            (200, ""),
        ),
        (
            "every allowed key",
            "POST",
            mv,
            {
                "name": "m",
                "source": RUN_URI,
                "run_id": RUN,
                "tags": [],
                "description": "d",
            },
            (200, ""),
        ),
    ):
        inner = Inner()
        got = request(make(inner), method, path, f, body)
        forwarded = [c for c in inner.calls if c[1] == path]
        check(
            "G8",
            f"{label}: {want[0]}",
            got == want and bool(forwarded) == (want[0] == 200),
            (got, inner.calls),
        )


def g9() -> None:
    """The gate's own parsing limits: an oversize body and a Basic credential with no colon."""
    f = basic("sovra-factory")
    inner = Inner()
    big = {"name": "e", "tags": [{"key": "k", "value": "x" * (2 * 1024 * 1024)}]}
    got = request(make(inner), "POST", "/api/2.0/mlflow/experiments/create", f, big)
    check("G9", "a body over the cap is 413", got == (413, "refused") and not inner.calls, got)
    nocolon = [(b"authorization", b"Basic " + base64.b64encode(b"sovra-factory"))]
    inner = Inner()
    got = request(make(inner), "GET", "/api/2.0/mlflow/runs/get", nocolon)
    check("G9", "a Basic credential with no colon is 401", got == (401, "unauthenticated"), got)


def g10() -> None:
    """R3-A2: a websocket is closed by the gate, never forwarded; /health is open only as exactly
    GET (or HEAD) /health."""
    inner = Inner()
    app = make(inner)
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app({"type": "websocket", "path": "/ws", "headers": []}, receive, send))
    check(
        "G10",
        "a websocket is closed (1008) and never reaches MLflow",
        sent == [{"type": "websocket.close", "code": 1008}] and not inner.calls,
        (sent, inner.calls),
    )
    for method, path in (
        ("POST", "/health"),
        ("GET", "/health/"),
        ("GET", "/healthz"),
        ("GET", "/Health"),
        ("PUT", "/health"),
    ):
        inner = Inner()
        got = request(make(inner), method, path, [])
        check(
            "G10",
            f"{method} {path} without a credential is not the open /health (401)",
            got == (401, "unauthenticated") and not inner.calls,
            (got, inner.calls),
        )
    inner = Inner()
    check(
        "G10",
        "HEAD /health is open",
        request(make(inner), "HEAD", "/health", []) == (200, "") and inner.calls,
    )


def main() -> int:
    g1_g2()
    g9()
    g10()
    g3_g5()
    g8()
    g6()
    g7()
    c1_c3()
    if FAILURES:
        print(f"\nFTF-R008-P1-F2: {len(FAILURES)} FAILED")
        return 1
    print("\nFTF-R008-P1-F2 gate and client: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
