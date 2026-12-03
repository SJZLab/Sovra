"""FTF-R008-P1-F1 (P1b-1) -- MLflow artifact routes against a foreign experiment, run inside the
placement's own MLflow image so the route list is read from the very version the server runs.

Not a test on its own: tests/integration/test_internal_placement.py mounts it into a container on
the `control` network and asserts on what it prints. It:

1. as the admin, makes a private experiment with a run, an artifact, a registered model version, a
   logged model with a file and a trace (the foreign targets);
2. as sovra-factory (not an admin, default NO_PERMISSIONS), makes its own experiment, run and file;
3. calls every artifact route the server serves, as no one, as sovra-factory and as the admin,
   against the foreign targets, and the read routes against sovra-factory's own run;
4. prints every artifact route the installed MLflow registers, so a route the table below does
   not probe fails the proof.

Output lines: `rules=<json>` and `probe=<json>`. Credentials come from the environment
(ADMIN_PW, FACTORY_PW) and are never printed.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

BASE = os.environ.get("MLFLOW_URL", "http://mlflow:5000")
ADMIN = ("sovra-admin", os.environ["ADMIN_PW"])
FACTORY = ("sovra-factory", os.environ["FACTORY_PW"])
SECRET_BYTES = b"SOVRA-FOREIGN-ARTIFACT-BYTES"


def call(method, path, who=None, body=None, raw=None, ctype="application/json", headers=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + path, method=method, data=data)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    if who is not None:
        token = base64.b64encode(f"{who[0]}:{who[1]}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    if data is not None:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def ok(method, path, who, body=None, raw=None, ctype="application/json"):
    status, payload = call(method, path, who, body, raw, ctype)
    if status != 200:
        raise SystemExit(f"setup {method} {path.split('?')[0]} -> {status}")
    return json.loads(payload or b"{}") if ctype == "application/json" or raw is None else {}


def artifact_path(uri: str) -> str:
    # --serve-artifacts: a run's artifact URI is mlflow-artifacts:/<experiment>/<run>/artifacts
    prefix = "mlflow-artifacts:/"
    if not uri.startswith(prefix):
        raise SystemExit(f"unexpected artifact uri scheme: {uri.split(':')[0]}")
    return uri[len(prefix) :].lstrip("/")


def upload(prefix: str, name: str, who, data: bytes) -> None:
    status, _ = call(
        "PUT",
        f"/api/2.0/mlflow-artifacts/artifacts/{prefix}/{name}",
        who,
        raw=data,
        ctype="application/octet-stream",
    )
    if status != 200:
        raise SystemExit(f"setup upload -> {status}")


def make_trace(experiment_id: str) -> str:
    os.environ["MLFLOW_TRACKING_USERNAME"], os.environ["MLFLOW_TRACKING_PASSWORD"] = ADMIN
    os.environ["MLFLOW_ENABLE_ASYNC_TRACE_LOGGING"] = "false"
    import mlflow

    mlflow.set_tracking_uri(BASE)
    mlflow.set_experiment(experiment_id=experiment_id)
    with mlflow.start_span(name="sovra-foreign-span") as span:
        span.set_inputs({"q": "x"})
    trace_id = mlflow.get_last_active_trace_id()
    if not trace_id:
        raise SystemExit("setup trace -> none")
    return trace_id


# A Flask view reads the artifact store (or trace data kept there) when its source names one of
# these; such a route is in scope even when "artifact" is not in its path (traces/get, batchGet).
_READS_ARTIFACTS = re.compile(
    r"artifact_repo|_get_artifact_repo|download_artifacts|_get_trace_artifact|get_trace\b"
    r"|batch_get_traces"
)


def routes() -> list[list[str]]:
    """Every artifact-serving (rule, method) the installed server registers: Flask rules whose
    path names an artifact or whose view reads the artifact store, and the native ASGI (FastAPI)
    routes, which answer before Flask, keyed `asgi:<path>`: those naming an artifact, and the
    OTLP trace ingest."""
    import inspect

    from mlflow.server import app
    from mlflow.server.fastapi_app import create_fastapi_app

    found = set()
    for rule in app.url_map.iter_rules():
        try:
            source = inspect.getsource(inspect.unwrap(app.view_functions[rule.endpoint]))
        except (OSError, TypeError):
            source = ""
        if "artifact" in rule.rule or _READS_ARTIFACTS.search(source):
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                found.add((rule.rule, method))

    asgi = create_fastapi_app(app)

    def walk(items, prefix=""):
        for item in items:
            if getattr(item, "methods", None) and getattr(item, "path", None):
                yield prefix + item.path, item.methods
            sub = getattr(item, "original_router", None) or getattr(item, "router", None)
            if sub is not None and sub is not asgi.router:
                yield from walk(sub.routes, prefix + (getattr(item, "prefix", "") or ""))

    seen_asgi = 0
    for path, methods in walk(asgi.routes):
        seen_asgi += 1
        if "artifact" in path or path.endswith("/traces"):
            for method in sorted(set(methods) - {"HEAD", "OPTIONS"}):
                found.add(("asgi:" + path, method))
    if not seen_asgi:
        raise SystemExit("no ASGI route enumerated: the route walk no longer matches this MLflow")
    return sorted([list(r) for r in found])


def main() -> int:
    tag = os.urandom(4).hex()
    # 1. the admin's private targets
    eid = ok("POST", "/api/2.0/mlflow/experiments/create", ADMIN, {"name": f"sovra-private-{tag}"})[
        "experiment_id"
    ]
    run = ok("POST", "/api/2.0/mlflow/runs/create", ADMIN, {"experiment_id": eid})["run"]["info"]
    rid, foreign = run["run_id"], artifact_path(run["artifact_uri"])
    upload(foreign, "secret.txt", ADMIN, SECRET_BYTES)
    model = f"sovra-private-model-{tag}"
    ok("POST", "/api/2.0/mlflow/registered-models/create", ADMIN, {"name": model})
    version = ok(
        "POST",
        "/api/2.0/mlflow/model-versions/create",
        ADMIN,
        {"name": model, "source": run["artifact_uri"], "run_id": rid},
    )["model_version"]["version"]
    logged = ok("POST", "/api/2.0/mlflow/logged-models", ADMIN, {"experiment_id": eid})["model"][
        "info"
    ]
    mid = logged["model_id"]
    upload(artifact_path(logged["artifact_uri"]), "model.txt", ADMIN, SECRET_BYTES)
    trace_id = make_trace(eid)

    # 2. sovra-factory's own run
    own_eid = ok(
        "POST", "/api/2.0/mlflow/experiments/create", FACTORY, {"name": f"sovra-factory-own-{tag}"}
    )["experiment_id"]
    own_run = ok("POST", "/api/2.0/mlflow/runs/create", FACTORY, {"experiment_id": own_eid})["run"][
        "info"
    ]
    own_rid, own = own_run["run_id"], artifact_path(own_run["artifact_uri"])
    upload(own, "mine.txt", FACTORY, b"factory-own-bytes")

    # 3. every artifact route, keyed by the rule and method it exercises
    table: list[tuple[Any, ...]] = []
    for pre in ("/api", "/ajax-api"):
        ma = f"{pre}/2.0/mlflow-artifacts"
        ml = f"{pre}/2.0/mlflow"
        table += [
            (f"{ma}/artifacts", "GET", f"{ma}/artifacts?path={foreign}", None, None, True),
            (
                f"{ma}/artifacts/<path:artifact_path>",
                "GET",
                f"{ma}/artifacts/{foreign}/secret.txt",
                None,
                None,
                True,
            ),
            (
                f"{ma}/artifacts/<path:artifact_path>",
                "PUT",
                f"{ma}/artifacts/{foreign}/intruder.txt",
                None,
                b"intruder",
                False,
            ),
            (
                f"{ma}/artifacts/<path:artifact_path>",
                "DELETE",
                f"{ma}/artifacts/{foreign}/secret.txt",
                None,
                None,
                False,
            ),
            (
                f"{ma}/mpu/create/<path:artifact_path>",
                "POST",
                f"{ma}/mpu/create/{foreign}/big.bin",
                {"path": "big.bin", "num_parts": 1},
                None,
                False,
            ),
            (
                f"{ma}/mpu/complete/<path:artifact_path>",
                "POST",
                f"{ma}/mpu/complete/{foreign}/big.bin",
                {"path": "big.bin", "upload_id": "x", "parts": []},
                None,
                False,
            ),
            (
                f"{ma}/mpu/abort/<path:artifact_path>",
                "POST",
                f"{ma}/mpu/abort/{foreign}/big.bin",
                {"path": "big.bin", "upload_id": "x"},
                None,
                False,
            ),
            (
                f"{ma}/presigned/<path:artifact_path>",
                "GET",
                f"{ma}/presigned/{foreign}/secret.txt",
                None,
                None,
                False,
            ),
            (f"{ml}/artifacts/list", "GET", f"{ml}/artifacts/list?run_id={rid}", None, None, True),
            (
                f"{ml}/artifacts/presigned-download-url",
                "POST",
                f"{ml}/artifacts/presigned-download-url",
                {"run_id": rid, "path": "secret.txt"},
                None,
                False,
            ),
            (
                f"{ml}/artifacts/presigned-upload-url",
                "POST",
                f"{ml}/artifacts/presigned-upload-url",
                {"run_id": rid, "path": "intruder.txt"},
                None,
                False,
            ),
            (
                f"{ml}/logged-models/<model_id>/artifacts/directories",
                "GET",
                f"{ml}/logged-models/{mid}/artifacts/directories",
                None,
                None,
                True,
            ),
        ]
    table += [
        (
            "/ajax-api/2.0/mlflow/logged-models/<model_id>/artifacts/files",
            "GET",
            f"/ajax-api/2.0/mlflow/logged-models/{mid}/artifacts/files?artifact_file_path=model.txt",
            None,
            None,
            True,
        ),
        (
            "/ajax-api/2.0/mlflow/get-trace-artifact",
            "GET",
            f"/ajax-api/2.0/mlflow/get-trace-artifact?request_id={trace_id}",
            None,
            None,
            True,
        ),
        (
            "/ajax-api/3.0/mlflow/get-trace-artifact",
            "GET",
            f"/ajax-api/3.0/mlflow/get-trace-artifact?request_id={trace_id}",
            None,
            None,
            True,
        ),
        (
            "/ajax-api/2.0/mlflow/upload-artifact",
            "POST",
            f"/ajax-api/2.0/mlflow/upload-artifact?run_uuid={rid}&path=intruder.txt",
            None,
            b"intruder",
            False,
        ),
        (
            "/get-artifact",
            "GET",
            f"/get-artifact?path=secret.txt&run_uuid={rid}",
            None,
            None,
            True,
        ),
        (
            "/model-versions/get-artifact",
            "GET",
            f"/model-versions/get-artifact?path=secret.txt&name={model}&version={version}",
            None,
            None,
            True,
        ),
    ]
    # trace content (span data) is served on routes without "artifact" in the path
    for pre in ("/api", "/ajax-api"):
        table += [
            (
                f"{pre}/3.0/mlflow/traces/get",
                "GET",
                f"{pre}/3.0/mlflow/traces/get?trace_id={trace_id}",
                None,
                None,
                True,
            ),
            (
                f"{pre}/3.0/mlflow/traces/batchGet",
                "GET",
                f"{pre}/3.0/mlflow/traces/batchGet?trace_ids={trace_id}",
                None,
                None,
                True,
            ),
        ]
    # the native ASGI routes answer these URLs before Flask: the same requests, keyed by them
    for pre in ("/api", "/ajax-api"):
        ma = f"{pre}/2.0/mlflow-artifacts/artifacts"
        table += [
            (
                f"asgi:{ma}/{{artifact_path:path}}",
                "GET",
                f"{ma}/{foreign}/secret.txt",
                None,
                None,
                True,
            ),
            (
                f"asgi:{ma}/{{artifact_path:path}}",
                "PUT",
                f"{ma}/{foreign}/intruder.txt",
                None,
                b"intruder",
                False,
            ),
        ]
    # OTLP ingest: spans written into the admin's experiment
    otlp = {"x-mlflow-experiment-id": eid}
    table.append(("asgi:/v1/traces", "POST", "/v1/traces", None, b"", False, otlp))
    markers = (SECRET_BYTES, b"secret.txt", b"sovra-foreign-span", trace_id.encode())
    results = []
    for entry in table:
        rule, method, path, body, raw, read = entry[:6]
        headers = entry[6] if len(entry) > 6 else None
        row = {"rule": rule, "method": method, "read": read}
        ctype = "application/json"
        if raw is not None:
            ctype = "application/x-protobuf" if headers else "application/octet-stream"
        for who_name, who in (("none", None), ("factory", FACTORY)):
            status, payload = call(method, path, who, body, raw, ctype, headers)
            row[who_name] = status
            if any(m in payload for m in markers):
                row[who_name + "_leak"] = True
        if read:
            status, payload = call(method, path, ADMIN, headers=headers)
            row["admin"] = status
            # the admin's answer carries the foreign content, so a 200 without it is a real refusal
            row["admin_sees"] = any(m in payload for m in markers)
        if rule.endswith("/traces/batchGet"):
            # MLflow answers 200 and drops traces the caller cannot read (redact_batch_trace_*)
            row["filters"] = True
        results.append(row)
    own_rows = {
        "get-artifact": f"/get-artifact?path=mine.txt&run_uuid={own_rid}",
        "proxy get": f"/api/2.0/mlflow-artifacts/artifacts/{own}/mine.txt",
        "proxy list": f"/api/2.0/mlflow-artifacts/artifacts?path={own}",
        "artifacts/list": f"/api/2.0/mlflow/artifacts/list?run_id={own_rid}",
    }
    own_status = {name: call("GET", path, FACTORY)[0] for name, path in own_rows.items()}
    # the foreign secret is still there and unchanged (no write route reached it)
    status, payload = call(
        "GET", f"/api/2.0/mlflow-artifacts/artifacts/{foreign}/secret.txt", ADMIN
    )
    print("rules=" + json.dumps(routes()))
    print(
        "probe="
        + json.dumps(
            {
                "rows": results,
                "own": own_status,
                "secret_intact": status == 200 and payload == SECRET_BYTES,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
