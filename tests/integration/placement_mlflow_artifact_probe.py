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
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("MLFLOW_URL", "http://mlflow:5000")
ADMIN = ("sovra-admin", os.environ["ADMIN_PW"])
FACTORY = ("sovra-factory", os.environ["FACTORY_PW"])
SECRET_BYTES = b"SOVRA-FOREIGN-ARTIFACT-BYTES"


def call(method, path, who=None, body=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + path, method=method, data=data)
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


def routes() -> list[list[str]]:
    from mlflow.server import app

    found = set()
    for rule in app.url_map.iter_rules():
        if "artifact" in rule.rule:
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                found.add((rule.rule, method))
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
    table = []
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
    results = []
    for rule, method, path, body, raw, read in table:
        row = {"rule": rule, "method": method, "read": read}
        for who_name, who in (("none", None), ("factory", FACTORY)):
            ctype = "application/octet-stream" if raw is not None else "application/json"
            status, payload = call(method, path, who, body, raw, ctype)
            row[who_name] = status
            if SECRET_BYTES in payload or b"secret.txt" in payload:
                row[who_name + "_leak"] = True
        if read:
            row["admin"] = call(method, path, ADMIN)[0]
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
