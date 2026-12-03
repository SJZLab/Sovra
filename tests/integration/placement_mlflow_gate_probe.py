"""FTF-R008-P1-F2 -- the MLflow gate probed from inside the placement's own MLflow image.

Not a test on its own: tests/integration/test_internal_placement.py mounts it into a container on
the `control` network and judges what it prints (`mlflow_gate_verdict`). It:

1. enumerates every (method, route) the installed MLflow serves -- the Flask app with MLflow's
   basic-auth routes added and the native FastAPI routes -- with the gate's own walk, against a
   throwaway SQLite auth store, and compares it with the pinned policy shipped in the image;
2. calls EVERY route of the policy as no one, as sovra-factory and as the admin, and records
   whether the gate refused it (its `x-sovra-gate` header) or let MLflow answer;
3. replays the round-2 attack: the admin makes a private experiment, run and secret.txt;
   sovra-factory creates its own registered model and asks for a version whose `source` points
   into the admin's run (s3://, mlflow-artifacts:/, runs:/), then tries to read secret.txt
   through every route that could serve it; a foreign `artifact_location`; the AI Gateway's
   secret store for both identities; and the legitimate sources (its own run, its own bucket).

Output: one `gate=<json>` line. Credentials come from the environment and are never printed.
"""

# ruff: noqa: E501 -- probe requests and labels read best on one line each

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

BASE = os.environ.get("MLFLOW_URL", "http://mlflow:5000")
ADMIN = ("sovra-admin", os.environ["ADMIN_PW"])
FACTORY = ("sovra-factory", os.environ["FACTORY_PW"])
POLICY = os.environ.get("SOVRA_MLFLOW_ROUTE_POLICY", "/opt/mlflow/gate/route-policy.json")
SECRET = b"SOVRA-FOREIGN-ARTIFACT-BYTES"


def call(method, path, who=None, body=None, raw=None, ctype="application/json"):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(BASE + path, method=method, data=data)
    if who is not None:
        req.add_header(
            "Authorization", "Basic " + base64.b64encode(f"{who[0]}:{who[1]}".encode()).decode()
        )
    if data is not None:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.headers.get("x-sovra-gate", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("x-sovra-gate", ""), exc.read()
    except OSError as exc:
        return 0, "", type(exc).__name__.encode()


def ok(method, path, who, body=None):
    status, gate, payload = call(method, path, who, body)
    if status != 200:
        raise SystemExit(f"setup {method} {path.split('?')[0]} -> {status} {gate}")
    return json.loads(payload or b"{}")


def served() -> list[list[str]]:
    """The installed MLflow's routes, enumerated by the gate's own walk (a separate process with
    a throwaway auth store, so this probe never touches the server's)."""
    tmp = tempfile.mkdtemp()
    ini = os.path.join(tmp, "auth.ini")
    with open(ini, "w") as f:
        f.write(
            "[mlflow]\ndefault_permission = NO_PERMISSIONS\n"
            f"database_uri = sqlite:///{tmp}/auth.db\nadmin_username = enum-admin\n"
            "admin_password = Enum-admin-0123456789\n"
            "authorization_function = mlflow.server.auth:authenticate_request_basic_auth\n"
        )
    code = (
        "import json, sovra_mlflow_gate as g\n"
        "from mlflow.server import app as flask_app\n"
        "from mlflow.server.auth import create_app\n"
        "print(json.dumps(sorted(map(list, g.served_routes(flask_app, create_app())))))\n"
    )
    env = {
        **os.environ,
        "MLFLOW_AUTH_CONFIG_PATH": ini,
        "MLFLOW_FLASK_SERVER_SECRET_KEY": "enum-only",
        "_MLFLOW_SGI_NAME": "uvicorn",
        "MLFLOW_DISABLE_AGENT_HINT": "1",
    }
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=300
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def request_fields(routes: list[list[str]]) -> dict[str, list[str]]:
    """For each factory route, the fields of MLflow's own request message (its protobuf), under both
    spellings MLflow's parser accepts (the proto name and the camelCase json_name), so the proof can
    pin which of them carry a source or location."""
    from mlflow.protos import databricks_pb2, model_registry_pb2, service_pb2

    wanted = {(m, r) for m, r in routes}
    found: dict[str, list[str]] = {}
    for svc in (service_pb2.MlflowService, model_registry_pb2.ModelRegistryService):
        for method in svc.DESCRIPTOR.methods:
            rpc = method.GetOptions().Extensions[databricks_pb2.rpc]
            for ep in rpc.endpoints:
                key = (ep.method, f"/api/{ep.since.major}.{ep.since.minor}{ep.path}")
                if key in wanted:
                    found[f"{key[0]} {key[1]}"] = sorted(
                        {n for f in method.input_type.fields for n in (f.name, f.json_name)}
                    )
    return found


def concrete(rule: str) -> str:
    path = re.sub(r"<path:[^>]+>", "zz9/zz9", rule)
    return re.sub(r"<[^>]+>", "zz9", path)


def main() -> int:
    policy = json.load(open(POLICY))
    classified = {(m, r): cls for cls in ("factory", "admin", "deny") for m, r in policy[cls]}
    report: dict[str, object] = {
        "served": served(),
        "classified": sorted(map(list, classified)),
        "factory_fields": request_fields(policy["factory"]),
    }
    rows = []
    for (method, rule), cls in sorted(classified.items()):
        path = concrete(rule)
        body: dict[str, object] | None = (
            {} if method in ("POST", "PATCH", "PUT", "DELETE") else None
        )
        row = {"method": method, "rule": rule, "class": cls}
        for name, who in (("none", None), ("factory", FACTORY), ("admin", ADMIN)):
            status, gate, _ = call(method, path, who, body)
            row[name] = [status, gate]
        rows.append(row)
    report["rows"] = rows

    # the round-2 attack and the legitimate sources
    tag = os.urandom(4).hex()
    eid = ok("POST", "/api/2.0/mlflow/experiments/create", ADMIN, {"name": f"sovra-private-{tag}"})[
        "experiment_id"
    ]
    run = ok("POST", "/api/2.0/mlflow/runs/create", ADMIN, {"experiment_id": eid})["run"]["info"]
    rid, uri = run["run_id"], run["artifact_uri"]
    path = uri.split("mlflow-artifacts:/", 1)[1].lstrip("/")
    call(
        "PUT",
        f"/api/2.0/mlflow-artifacts/artifacts/{path}/secret.txt",
        ADMIN,
        raw=SECRET,
        ctype="application/octet-stream",
    )
    model = f"sovra-factory-own-{tag}"
    ok("POST", "/api/2.0/mlflow/registered-models/create", FACTORY, {"name": model})
    attack = {}
    for label, source in (
        ("s3", f"s3://mlflow-artifacts/{path}"),
        ("mlflow-artifacts", uri),
        ("runs", f"runs:/{rid}/"),
        ("s3-with-run", f"s3://mlflow-artifacts/{path}"),
    ):
        body = {"name": model, "source": source}
        if label == "s3-with-run":
            body["run_id"] = rid
        status, gate, _ = call("POST", "/api/2.0/mlflow/model-versions/create", FACTORY, body)
        attack[label] = [status, gate]
    # Spelling and method variants of the same attack: a json_name alias of a refused field, a
    # lower-case method (werkzeug upper-cases it), a Factory-bucket source carrying a foreign run.
    variants: dict[str, list[object]] = {}
    variant_cases: list[tuple[str, str, str, dict[str, object]]] = [
        (
            "artifactLocation",
            "POST",
            "/api/2.0/mlflow/experiments/create",
            {
                "name": f"sovra-factory-camel-{tag}",
                "artifactLocation": f"s3://mlflow-artifacts/{eid}",
            },
        ),
        (
            "modelId",
            "POST",
            "/api/2.0/mlflow/model-versions/create",
            {
                "name": model,
                "source": "s3://sovra-training/models/m2",
                "modelId": "m-0123456789abcdef0123456789abcdef",
            },
        ),
        (
            "runLink",
            "POST",
            "/api/2.0/mlflow/model-versions/create",
            {"name": model, "source": "s3://sovra-training/models/m2", "runLink": uri},
        ),
        (
            "runId alias",
            "POST",
            "/api/2.0/mlflow/model-versions/create",
            {"name": model, "source": uri, "runId": rid},
        ),
        ("post", "post", "/api/2.0/mlflow/model-versions/create", {"name": model, "source": uri}),
        (
            "Post",
            "Post",
            "/api/2.0/mlflow/experiments/create",
            {
                "name": f"sovra-factory-case-{tag}",
                "artifact_location": f"s3://mlflow-artifacts/{eid}",
            },
        ),
        (
            "bucket with foreign run_id",
            "POST",
            "/api/2.0/mlflow/model-versions/create",
            {"name": model, "source": "s3://sovra-training/models/m2", "run_id": rid},
        ),
    ]
    for label, method, route, variant in variant_cases:
        status, gate, _ = call(method, route, FACTORY, variant)
        variants[label] = [status, gate]
    reads = {}
    for label, p in (
        (
            "model-version get-artifact",
            f"/model-versions/get-artifact?name={model}&version=1&path=secret.txt",
        ),
        (
            "get-download-uri",
            f"/api/2.0/mlflow/model-versions/get-download-uri?name={model}&version=1",
        ),
        ("get-artifact", f"/get-artifact?path=secret.txt&run_uuid={rid}"),
        ("proxy get", f"/api/2.0/mlflow-artifacts/artifacts/{path}/secret.txt"),
    ):
        status, gate, payload = call("GET", p, FACTORY)
        reads[label] = [status, gate, SECRET in payload or path.encode() in payload]
    status, gate, _ = call(
        "POST",
        "/api/2.0/mlflow/experiments/create",
        FACTORY,
        {"name": f"sovra-factory-loc-{tag}", "artifact_location": f"s3://mlflow-artifacts/{eid}"},
    )
    artifact_location = [status, gate]
    gateway = {}
    for name, who in (("factory", FACTORY), ("admin", ADMIN)):
        status, gate, _ = call(
            "POST",
            "/api/3.0/mlflow/gateway/secrets/create",
            who,
            {"secret_name": f"probe-{tag}", "secret_value": "probe-value", "provider": "openai"},
        )
        gateway[name] = [status, gate]
    # legitimate: the factory's own run, and the factory's own bucket
    own_eid = ok(
        "POST", "/api/2.0/mlflow/experiments/create", FACTORY, {"name": f"sovra-factory-exp-{tag}"}
    )["experiment_id"]
    own = ok("POST", "/api/2.0/mlflow/runs/create", FACTORY, {"experiment_id": own_eid})["run"][
        "info"
    ]
    legit = {}
    bucket_version = ""
    for label, body in (
        (
            "own run",
            {"name": model, "source": own["artifact_uri"] + "/model", "run_id": own["run_id"]},
        ),
        (
            "own bucket",
            {"name": model, "source": "s3://sovra-training/models/m1", "run_id": own["run_id"]},
        ),
        ("own run, foreign run_id", {"name": model, "source": own["artifact_uri"], "run_id": rid}),
    ):
        status, gate, payload = call("POST", "/api/2.0/mlflow/model-versions/create", FACTORY, body)
        legit[label] = [status, gate]
        if label == "own bucket" and status == 200:
            bucket_version = json.loads(payload)["model_version"]["version"]
    # A Factory-bucket source can never be served back by MLflow: its own S3 identity has no access
    # to the Factory's object store. Asked as the admin (who passes the gate), MLflow cannot read it.
    status, _, payload = call(
        "GET",
        f"/model-versions/get-artifact?name={model}&version={bucket_version}&path=m1",
        ADMIN,
    )
    report["factory_bucket_served"] = [
        status,
        bool(bucket_version) and status == 200 and bool(payload),
    ]
    report.update(
        attack=attack,
        variants=variants,
        reads=reads,
        artifact_location=artifact_location,
        gateway=gateway,
        legit=legit,
    )
    print("gate=" + json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
