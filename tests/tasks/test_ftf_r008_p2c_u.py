#!/usr/bin/env python3
# ruff: noqa: E501 -- fault patterns and check labels read best on one line each
"""FTF-R008-P2c-U -- dataset upload wired in both shipped placements; the upload destination is
governed by the private boundary.

Control-plane conditions (2026-12-09), the product-code part proven here:
  (5) the upload store is declared on the boundary's `data` surface; under an enforced boundary a
      configured upload endpoint (SOVRA_UPLOAD_S3_ENDPOINT) the boundary does not declare stops the
      API at start with a typed refusal (upload_endpoint_not_permitted_by_private_boundary), and
      `presign_part_urls` (the only caller of `presign_url` on the product path) refuses to sign a
      URL for an undeclared host. A presigned grant lives at most PRESIGN_MAX_EXPIRES_SECONDS
      (300 s), is bound to one object key, one method (PUT) and one part, and never outlives the
      session.
  The placements' own declarations, read from the committed files: the compact placement's API
  endpoint and the web UI's upload origin are the one store `boundary.json` declares on `data`;
  the chart declares `provided.objectStore.upload` on `data` and hands the API exactly that.

Criterion ids FTF-R008-P2C-U-START, -PRESIGN, -MANIFESTS, -INVENTORY, -CORS. Self-injected faults (FAULTS) must each
turn the suite RED (run in place, restored byte for byte).

Run directly: uv run python3 tests/tasks/test_ftf_r008_p2c_u.py
"""

from __future__ import annotations

import ast
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402

from app.datasets import direct_object_storage_upload as dos  # noqa: E402
from app.services.storage_semantics_client import (  # noqa: E402
    PRESIGN_MAX_EXPIRES_SECONDS,
    S3Credentials,
    S3Endpoint,
)

FAILURES: list[str] = []
# The mutation gate sets this for a run against a mutant: stop at the first failed check and skip
# the in-file fault matrix (it proves the proof, not the mutant).
MUTANT = os.environ.get("MUTATION_GATE_MUTANT") == "1"
MODULE = ROOT / "apps" / "api" / "app" / "datasets" / "direct_object_storage_upload.py"
MAIN = ROOT / "apps" / "api" / "app" / "main.py"
COMPACT_BOUNDARY = ROOT / "infra" / "internal" / "boundary.json"
COMPOSE = ROOT / "infra" / "internal" / "compose.yaml"
HELM_BOUNDARY = ROOT / "infra" / "internal" / "helm" / "templates" / "boundary.yaml"
HELM_FACTORY = ROOT / "infra" / "internal" / "helm" / "templates" / "factory.yaml"
HELM_VALUES = ROOT / "infra" / "internal" / "helm" / "values.yaml"
REFUSAL_CODE = "upload_endpoint_not_permitted_by_private_boundary"
UPLOAD_HOST = "seaweedfs-upload"
UPLOAD_ORIGIN = f"https://{UPLOAD_HOST}:8333"
UPLOAD_NETWORK = "10.231.5.0/24"


class _Stop(Exception):
    pass


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")
        if MUTANT:
            raise _Stop


def _outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- the outcome under test
        return exc


def _endpoint(
    scheme: str, host: str, port: int, network: str = "10.0.0.0/8", name: str = "upload-store"
) -> dict[str, Any]:
    return {"name": name, "scheme": scheme, "host": host, "port": port, "network": network}


def _boundary(**surfaces_in: list[dict[str, Any]]) -> pb.PrivateBoundary:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "r008-p2c-u",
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


STORE = _endpoint("https", "uploads.corp.internal", 8333)


def _refused(out: Any) -> bool:
    return (
        type(out) is dos.UploadEndpointNotPermittedError
        and out.code == REFUSAL_CODE
        and isinstance(out, dos.UploadStorageUnavailableError)
        and "corp" not in str(out)
        and "uploads" not in str(out).replace("upload endpoint", "")
    )


class _ProcessBoundary:
    """Install `boundary` as the process's boundary (what SOVRA_PRIVATE_BOUNDARY loads)."""

    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def test_require() -> None:
    cid = "FTF-R008-P2C-U-START"
    require = dos.require_upload_endpoint_in_boundary
    declared = _boundary(data=[STORE])
    for label, endpoint, boundary, ok in (
        ("no boundary, any endpoint", "https://anywhere.example:9000", None, True),
        ("boundary, no endpoint configured", None, declared, True),
        ("boundary, empty endpoint", "  ", declared, True),
        ("declared exactly", "https://uploads.corp.internal:8333", declared, True),
        ("declared, trailing path", "https://uploads.corp.internal:8333/", declared, True),
        ("declared, surrounding spaces", "  https://uploads.corp.internal:8333", declared, True),
        ("declared, trailing spaces", "https://uploads.corp.internal:8333  ", declared, True),
        # a Unicode space urlsplit keeps (it strips only C0 and ASCII space): stripped first
        (
            "declared, a leading em space",
            "\u2003https://uploads.corp.internal:8333",
            declared,
            True,
        ),
        ("undeclared host", "https://evil.example:8333", declared, False),
        ("declared host, another port", "https://uploads.corp.internal:9333", declared, False),
        ("declared host, plain http", "http://uploads.corp.internal:8333", declared, False),
        (
            "default port left out (443, not declared)",
            "https://uploads.corp.internal",
            declared,
            False,
        ),
        (
            "declared only on training",
            "https://uploads.corp.internal:8333",
            _boundary(training=[STORE]),
            False,
        ),
        (
            "declared only on browser",
            "https://uploads.corp.internal:8333",
            _boundary(browser=[STORE]),
            False,
        ),
        ("not a URL", "uploads.corp.internal:8333", declared, False),
        ("unknown scheme", "ftp://uploads.corp.internal:8333", declared, False),
        ("empty boundary", "https://uploads.corp.internal:8333", _boundary(), False),
    ):
        out = _outcome(partial(require, endpoint, boundary))
        check(
            cid,
            f"require_upload_endpoint_in_boundary, {label}: {'passes' if ok else 'refused'} ({out!r})",
            out is None if ok else _refused(out),
        )
    default_port = _boundary(data=[_endpoint("https", "uploads.corp.internal", 443)])
    check(
        cid,
        "an endpoint written without its port is the scheme's default port",
        require("https://uploads.corp.internal", default_port) is None,
    )
    check(
        cid,
        "the refusal is typed, coded and content-free",
        dos.UploadEndpointNotPermittedError.code == REFUSAL_CODE
        and str(dos.UploadEndpointNotPermittedError())
        == "the upload endpoint is not permitted by the private boundary"
        and dos.UPLOAD_SURFACE == "data",
    )


def test_start() -> None:
    """create_app's upload-endpoint start check, through the real app factory."""
    cid = "FTF-R008-P2C-U-START"
    from packages.security.boundary_database import PlatformDatabaseNotPermittedError

    idp = _endpoint("https", "idp.internal.example", 443, name="idp")
    gw = _endpoint("https", "litellm.internal.example", 443, name="litellm")
    web = _endpoint("https", "factory.internal.example", 443, name="web-ui")
    app_env = {
        "SOVRA_ENVIRONMENT": "staging",
        "SOVRA_DATABASE_URL": "postgresql+psycopg://sovra_app@db.internal:5432/sovra",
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
        "SOVRA_OIDC_CLIENT_SECRET_VALUE": secrets.token_hex(16),
        "SOVRA_SESSION_SIGNING_KEY_VALUE": secrets.token_hex(32),
    }
    names = [*app_env, "SOVRA_UPLOAD_S3_ENDPOINT"]
    old = {k: os.environ.get(k) for k in names}
    os.environ.update(app_env)
    base = {"identity": [idp], "gateway": [gw], "browser": [web]}
    try:
        import app.main as main_module

        for label, endpoint, boundary, expected in (
            (
                "upload endpoint undeclared",
                "https://uploads.corp.internal:8333",
                _boundary(**base),
                dos.UploadEndpointNotPermittedError,
            ),
            (
                "upload endpoint declared on another port",
                "https://uploads.corp.internal:8333",
                _boundary(**base, data=[dict(STORE, port=9333)]),
                dos.UploadEndpointNotPermittedError,
            ),
            (
                "upload endpoint declared on training only",
                "https://uploads.corp.internal:8333",
                _boundary(**base, training=[STORE]),
                dos.UploadEndpointNotPermittedError,
            ),
            # past the upload check, the next refusal is the undeclared platform database
            (
                "upload endpoint declared on data",
                "https://uploads.corp.internal:8333",
                _boundary(**base, data=[STORE]),
                PlatformDatabaseNotPermittedError,
            ),
            (
                "no upload endpoint configured",
                None,
                _boundary(**base),
                PlatformDatabaseNotPermittedError,
            ),
        ):
            if endpoint is None:
                os.environ.pop("SOVRA_UPLOAD_S3_ENDPOINT", None)
            else:
                os.environ["SOVRA_UPLOAD_S3_ENDPOINT"] = endpoint
            with _ProcessBoundary(boundary):
                out = _outcome(main_module.create_app)
            ok = _refused(out) if expected is dos.UploadEndpointNotPermittedError else True
            check(
                cid,
                f"create_app, {label}: {expected.__name__} ({out!r})",
                type(out) is expected and ok,
            )
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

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
        "create_app checks the upload endpoint after the browser origin, before the database",
        "require_upload_endpoint_in_boundary" in order
        and order.index("require_browser_origin_in_boundary")
        < order.index("require_upload_endpoint_in_boundary")
        < order.index("create_platform_engine"),
    )
    call = next(
        c
        for c in ast.walk(create)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Name)
        and c.func.id == "require_upload_endpoint_in_boundary"
    )
    check(
        cid,
        "create_app passes the configured upload endpoint and the process boundary",
        ast.unparse(call.args[0]) == "os.environ.get('SOVRA_UPLOAD_S3_ENDPOINT')"
        and ast.unparse(call.args[1]) == "boundary",
    )


def _settings(host: str = "uploads.corp.internal", port: int = 8333) -> dos.UploadStorageSettings:
    return dos.UploadStorageSettings(
        endpoint=S3Endpoint("https", host, port),
        credentials=S3Credentials("AKIA" + secrets.token_hex(8).upper(), secrets.token_hex(20)),
        bucket="sovra-uploads",
    )


def test_presign() -> None:
    cid = "FTF-R008-P2C-U-PRESIGN"
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    target = dos.UploadTarget(
        object_key="uploads/0b6f/obj",
        declared_size_bytes=dos.DEFAULT_PART_BYTES * 2 + 7,
        declared_sha256="0" * 64,
        declared_content_type="text/csv",
        expires_at=now + timedelta(hours=1),
    )
    settings = _settings()

    def grants(boundary: object, s: dos.UploadStorageSettings = settings) -> Any:
        return _outcome(
            lambda: dos.presign_part_urls(s, target, "up-1", [1, 2, 3], now=now, boundary=boundary)
        )

    out = grants(_boundary(data=[STORE]))
    check(cid, f"declared on data: three grants ({out!r})", isinstance(out, list) and len(out) == 3)
    if isinstance(out, list):
        for g in out:
            parts = urlsplit(g.url)
            query = parse_qs(parts.query)
            check(
                cid,
                f"grant {g.part_number}: the declared store, one key, PUT, its part, 300 s",
                g.url.startswith(
                    "https://uploads.corp.internal:8333/sovra-uploads/uploads/0b6f/obj?"
                )
                and parts.path == "/sovra-uploads/uploads/0b6f/obj"
                and g.method == "PUT"
                and query.get("partNumber") == [str(g.part_number)]
                and query.get("uploadId") == ["up-1"]
                and query.get("X-Amz-Expires") == [str(PRESIGN_MAX_EXPIRES_SECONDS)]
                and query.get("X-Amz-SignedHeaders") == ["content-length;host"]
                and g.expires_at == now + timedelta(seconds=300),
            )
    check(cid, "the presign ceiling is 300 s (Section 65.2)", PRESIGN_MAX_EXPIRES_SECONDS == 300)
    short = dos.UploadTarget(**{**target.__dict__, "expires_at": now + timedelta(seconds=40)})
    (g,) = dos.presign_part_urls(settings, short, "up-1", [1], now=now, boundary=None)
    check(
        cid,
        "a grant never outlives its session",
        g.expires_at == now + timedelta(seconds=40) and "X-Amz-Expires=40" in g.url,
    )
    for label, boundary in (
        ("no data endpoint", _boundary()),
        ("declared on training only", _boundary(training=[STORE])),
        ("declared on browser only", _boundary(browser=[STORE])),
        ("declared on another port", _boundary(data=[dict(STORE, port=443)])),
        ("declared plain http", _boundary(data=[dict(STORE, scheme="http")])),
        ("another host declared", _boundary(data=[dict(STORE, host="uploads.other.internal")])),
    ):
        out = grants(boundary)
        check(cid, f"presign refused, {label}: no URL signed ({out!r})", _refused(out))
    check(cid, "no boundary: URLs signed as before", isinstance(grants(None), list))
    # the default is the process's own boundary (SOVRA_PRIVATE_BOUNDARY)
    with _ProcessBoundary(_boundary(data=[dict(STORE, host="uploads.other.internal")])):
        out = _outcome(lambda: dos.presign_part_urls(settings, target, "up-1", [1], now=now))
    check(cid, f"presign under the process boundary, undeclared: refused ({out!r})", _refused(out))
    with _ProcessBoundary(_boundary(data=[STORE])):
        out = _outcome(lambda: dos.presign_part_urls(settings, target, "up-1", [1], now=now))
    check(
        cid,
        f"presign under the process boundary, declared: signed ({out!r})",
        isinstance(out, list),
    )
    # the refusal comes before any argument check: nothing is signed or validated past it
    out = _outcome(
        lambda: dos.presign_part_urls(settings, target, "up-1", [99], now=now, boundary=_boundary())
    )
    check(cid, f"the boundary is checked before anything else ({out!r})", _refused(out))
    # the only product caller of presign_url is presign_part_urls
    callers = []
    for path in (ROOT / "apps" / "api" / "app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == "presign_url")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "presign_url")
            ):
                callers.append(path.relative_to(ROOT).as_posix())
    check(
        cid,
        f"presign_url is called on the product path only by presign_part_urls ({callers})",
        callers == ["apps/api/app/datasets/direct_object_storage_upload.py"],
    )


def _compose() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def test_manifests() -> None:
    cid = "FTF-R008-P2C-U-MANIFESTS"
    services = _compose()["services"]
    api_env = services["factory-api"].get("environment") or {}
    endpoint = api_env.get("SOVRA_UPLOAD_S3_ENDPOINT")
    check(
        cid,
        f"compact: the API's upload endpoint is the upload store ({endpoint!r})",
        endpoint == UPLOAD_ORIGIN
        and api_env.get("SOVRA_UPLOAD_S3_BUCKET") == "sovra-uploads"
        and not any(k.startswith("SOVRA_UPLOAD_S3_") and "KEY" in k for k in api_env),
    )
    args = ((services["factory-web"].get("build") or {}).get("args")) or {}
    check(
        cid,
        f"compact: the web UI's upload origin is exactly that origin ({args.get('NEXT_PUBLIC_UPLOAD_ORIGIN')!r})",
        args.get("NEXT_PUBLIC_UPLOAD_ORIGIN") == UPLOAD_ORIGIN,
    )
    boundary = pb.load_private_boundary(COMPACT_BOUNDARY)
    data = [e for e in boundary.surfaces["data"] if e.host == UPLOAD_HOST]
    check(
        cid,
        "compact: boundary.json declares the upload store on data, on the upload network only",
        len(data) == 1
        and (data[0].scheme, data[0].port, str(data[0].network)) == ("https", 8333, UPLOAD_NETWORK)
        and all(
            e.host != UPLOAD_HOST
            for surface, entries in boundary.surfaces.items()
            if surface != "data"
            for e in entries
        ),
    )
    out = _outcome(lambda: dos.require_upload_endpoint_in_boundary(endpoint, boundary))
    check(cid, f"compact: the API starts with its own endpoint and manifest ({out!r})", out is None)
    template = HELM_BOUNDARY.read_text(encoding="utf-8")
    check(
        cid,
        "chart: the boundary declares provided.objectStore.upload on data",
        re.search(
            r"^      data:\n(?:        - .*\n)*        - \{name: upload-store, scheme: https, host: \{\{ \$up\.host \}\}, port: \{\{ \$up\.port \}\}, network: \{\{ \$upnet \}\}\}\n",
            template,
            re.M,
        )
        is not None
        and "$up := .Values.provided.objectStore.upload" in template,
    )
    factory = HELM_FACTORY.read_text(encoding="utf-8")
    check(
        cid,
        "chart: the API's and the CORS job's upload endpoint is that declaration (https, host, port)",
        factory.count(
            '{name: SOVRA_UPLOAD_S3_ENDPOINT, value: {{ printf "https://%s:%v" $up.host $up.port | quote }}}'
        )
        == 2
        and 'printf "http://' not in factory
        and "{name: SOVRA_UPLOAD_S3_BUCKET, value: sovra-uploads}" in factory,
    )
    values = yaml.safe_load(HELM_VALUES.read_text(encoding="utf-8"))
    up = values["provided"]["objectStore"].get("upload") or {}
    check(
        cid,
        f"chart: provided.objectStore.upload is declared like the other provided stores ({up})",
        set(up) == {"host", "port", "network", "caSecret"} and up["port"] == 443,
    )


def test_inventory() -> None:
    """Condition (4), Law 18: the upload store's identities are in scripts/data_exposure_check.py's
    s3_identity inventory, each with credentials, scoped to sovra-uploads, no Admin; the gate goes
    RED on an unauthenticated identity added to that very file."""
    cid = "FTF-R008-P2C-U-INVENTORY"
    import importlib.util
    import shutil
    import tempfile

    spec = importlib.util.spec_from_file_location(
        "dec", ROOT / "scripts" / "data_exposure_check.py"
    )
    assert spec and spec.loader
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    rel = "infra/internal/seaweedfs/upload-s3-identity.json"
    inventoried = [p.relative_to(ROOT).as_posix() for p in ROOT.glob(gate.S3_IDENTITY_GLOB)]
    check(
        cid,
        f"the upload identities are in the s3_identity inventory ({inventoried})",
        rel in inventoried,
    )
    check(cid, "the gate passes the repository", gate.check_s3_identity(ROOT) == [])
    doc = json.loads((ROOT / rel).read_text(encoding="utf-8"))
    actions = {i["name"]: i["actions"] for i in doc["identities"]}
    check(
        cid,
        f"default deny: each identity only its own actions on sovra-uploads ({actions})",
        actions
        == {
            "upload-api": ["Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"],
            "upload-reader": ["Read:sovra-uploads", "List:sovra-uploads"],
            # FTF-R008-P3c: the upload sweeper's own credentials (SeaweedFS lists multipart uploads only
            # for Read and aborts them for Write).
            "upload-sweeper": ["Read:sovra-uploads", "List:sovra-uploads", "Write:sovra-uploads"],
        }
        and all(i.get("credentials") for i in doc["identities"]),
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / rel
        target.parent.mkdir(parents=True)
        shutil.copy(ROOT / rel, target)
        bad = dict(doc, identities=[*doc["identities"], {"name": "anonymous", "actions": ["Read"]}])
        target.write_text(json.dumps(bad), encoding="utf-8")
        check(
            cid,
            "an anonymous identity there turns the gate RED",
            gate.check_s3_identity(Path(tmp)) != [],
        )


UPLOAD_BUCKET_JOB = ROOT / "infra" / "internal" / "factory" / "upload_bucket.py"


def _load_job() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location("upload_bucket", UPLOAD_BUCKET_JOB)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeS3:
    """A stand-in for boto3's client in the CORS job's own unit proof (never on a product path):
    it records the rule written and answers the read-back with `answer`."""

    def __init__(self, answer: Any = None, fail: list[BaseException] | None = None) -> None:
        self.answer = answer
        self.fail = list(fail or [])
        self.written: list[Any] = []

    def put_bucket_cors(self, Bucket: str, CORSConfiguration: Any) -> None:  # noqa: N803
        if self.fail:
            raise self.fail.pop(0)
        self.written.append((Bucket, CORSConfiguration))

    def get_bucket_cors(self, Bucket: str) -> Any:  # noqa: N803
        rules = self.written[-1][1]["CORSRules"] if self.answer is None else self.answer
        return {"CORSRules": [dict(r, ID="x") for r in rules]}


def test_cors_job() -> None:
    """The upload-bucket one-shot (infra/internal/factory/upload_bucket.py): exactly one rule,
    PUT from exactly the web origin, read back; anything else exits 1; bounded retries."""
    cid = "FTF-R008-P2C-U-CORS"
    from botocore.exceptions import ClientError, EndpointConnectionError

    job = _load_job()
    rule = job.expected_rule("https://web.corp.internal")
    check(
        cid,
        f"the rule is PUT from the one origin, ETag exposed, 300 s ({rule})",
        rule
        == {
            "AllowedOrigins": ["https://web.corp.internal"],
            "AllowedMethods": ["PUT"],
            "AllowedHeaders": ["content-type"],
            "ExposeHeaders": ["ETag"],
            "MaxAgeSeconds": 300,
        },
    )
    for value, ok in (
        ("https://web.corp.internal", True),
        ("http://127.0.0.1:3000", True),
        ("https://web.corp.internal/", True),
        ("*", False),
        ("https://*.corp.internal", False),
        ("https://a.internal,https://b.internal", False),
        ("https://web.corp.internal/app", False),
        ("https://u@web.corp.internal", False),
        ("ftp://web.corp.internal", False),
        ("https://web.corp.internal?x=1", False),
        ("https://web.corp.internal#f", False),
        ("https://web.corp.internal/ ", False),
        ("HTTPS://web.corp.internal", False),
        ("", False),
    ):
        out = _outcome(partial(job._origin, value))
        check(
            cid,
            f"origin {value!r}: {'accepted' if ok else 'refused'} ({out!r})",
            (isinstance(out, str) and out == value.rstrip("/"))
            if ok
            else isinstance(out, SystemExit),
        )
    env = {
        "SOVRA_UPLOAD_S3_ENDPOINT": "https://seaweedfs-upload:8333",
        "SOVRA_UPLOAD_S3_BUCKET": "sovra-uploads",
        "SOVRA_UPLOAD_ALLOWED_ORIGIN": "http://127.0.0.1:3000",
        "SOVRA_BUCKET_WAIT_SECONDS": "0",
    }
    keys = {
        "sovra_s3_upload_api_access_key": "AK" + secrets.token_hex(6),
        "sovra_s3_upload_api_secret_key": secrets.token_hex(16),
    }

    def run(
        fake: _FakeS3, environ: dict[str, str] = env, secret_values: dict[str, str] = keys
    ) -> Any:
        made: list[dict[str, Any]] = []
        old_env = {k: os.environ.get(k) for k in environ}
        os.environ.update(environ)
        orig_client, orig_secret, orig_sleep = job.boto3.client, job._secret, job.time.sleep

        def client(*_a: Any, **k: Any) -> _FakeS3:
            made.append(k)
            return fake

        job.boto3.client = client
        job._secret = lambda name: secret_values[name]
        job.time.sleep = lambda _s: None
        try:
            return _outcome(job.main), made
        finally:
            job.boto3.client, job._secret, job.time.sleep = orig_client, orig_secret, orig_sleep
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    fake = _FakeS3()
    out, made = run(fake)
    check(
        cid,
        f"a clean run writes exactly the rule to sovra-uploads and exits 0 ({out!r})",
        out == 0
        and fake.written
        == [("sovra-uploads", {"CORSRules": [job.expected_rule("http://127.0.0.1:3000")]})]
        and len(made) == 1
        and made[0]["endpoint_url"] == "https://seaweedfs-upload:8333"
        and made[0]["aws_access_key_id"] == keys["sovra_s3_upload_api_access_key"]
        and made[0]["aws_secret_access_key"] == keys["sovra_s3_upload_api_secret_key"]
        and made[0]["region_name"] == "us-east-1",
    )
    wide = [dict(job.expected_rule("http://127.0.0.1:3000"), AllowedOrigins=["*"])]
    for label, answer in (
        ("another origin read back", wide),
        ("a second rule read back", [job.expected_rule("http://127.0.0.1:3000")] * 2),
        ("no rule read back", []),
        (
            "GET added",
            [dict(job.expected_rule("http://127.0.0.1:3000"), AllowedMethods=["PUT", "GET"])],
        ),
    ):
        out, _ = run(_FakeS3(answer=answer))
        check(cid, f"read-back {label}: exit 1 ({out!r})", out == 1)
    denied = ClientError(
        {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
        "PutBucketCors",
    )
    fake = _FakeS3(fail=[denied])
    out, _ = run(fake, dict(env, SOVRA_BUCKET_WAIT_SECONDS="60"))
    check(
        cid,
        f"a refusal is final at once: exit 1, nothing written ({out!r})",
        out == 1 and not fake.written,
    )
    busy = ClientError(
        {"Error": {"Code": "ServiceUnavailable"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
        "PutBucketCors",
    )
    fake = _FakeS3(fail=[busy, EndpointConnectionError(endpoint_url="https://x"), busy])
    out, _ = run(fake, dict(env, SOVRA_BUCKET_WAIT_SECONDS="60"))
    check(
        cid,
        f"not-ready answers are retried within the bound, then success ({out!r})",
        out == 0 and len(fake.written) == 1,
    )
    # exactly at the bound the job still tries once more (it gives up only past it)
    orig_clock = job.time.monotonic
    job.time.monotonic = lambda: 100.0
    try:
        fake = _FakeS3(fail=[busy])
        out, _ = run(fake, dict(env, SOVRA_BUCKET_WAIT_SECONDS="0"))
    finally:
        job.time.monotonic = orig_clock
    check(
        cid,
        f"at the bound itself one more attempt is made ({out!r})",
        out == 0 and len(fake.written) == 1,
    )
    fake = _FakeS3(fail=[busy] * 3)
    out, _ = run(fake, dict(env, SOVRA_BUCKET_WAIT_SECONDS="-1"))
    check(cid, f"past the bound a not-ready store exits 1 ({out!r})", out == 1 and not fake.written)
    for label, bad in (
        ("plain http endpoint", dict(env, SOVRA_UPLOAD_S3_ENDPOINT="http://seaweedfs-upload:8333")),
        (
            "an upper-case scheme",
            dict(env, SOVRA_UPLOAD_S3_ENDPOINT="HTTPS://seaweedfs-upload:8333"),
        ),
        ("no bucket", dict(env, SOVRA_UPLOAD_S3_BUCKET="")),
        ("a wildcard origin", dict(env, SOVRA_UPLOAD_ALLOWED_ORIGIN="*")),
    ):
        fake = _FakeS3()
        out, made = run(fake, bad)
        check(
            cid,
            f"{label}: refused before any client ({out!r})",
            isinstance(out, SystemExit) and not made,
        )
    reason, retry = job._reason(busy)
    check(
        cid,
        "a 503 is worth retrying, named by its code",
        retry and reason == "ServiceUnavailable (HTTP 503)",
    )
    reason, retry = job._reason(denied)
    check(cid, "a 403 is not", not retry and reason == "AccessDenied (HTTP 403)")
    reason, retry = job._reason(
        ClientError({"Error": {}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "x")
    )
    check(cid, "a 5xx without a code is retried", retry and reason == "ClientError (HTTP 500)")
    reason, retry = job._reason(
        ClientError(
            {"Error": {"Code": "InvalidAccessKeyId"}, "ResponseMetadata": {"HTTPStatusCode": 403}},
            "x",
        )
    )
    check(
        cid,
        "an identity not loaded yet (403 InvalidAccessKeyId) is retried",
        retry and reason == "InvalidAccessKeyId (HTTP 403)",
    )
    reason, retry = job._reason(ValueError("x"))
    check(cid, "an unknown error is not retried", not retry and reason == "ValueError")
    with tempfile.TemporaryDirectory() as tmp:
        orig = job.Path
        try:
            (Path(tmp) / "run" / "secrets").mkdir(parents=True)
            (Path(tmp) / "run" / "secrets" / "k").write_text("  value \n", encoding="utf-8")
            (Path(tmp) / "run" / "secrets" / "e").write_text(" \n", encoding="utf-8")
            job.Path = lambda *parts: orig(tmp, *[p.lstrip("/") for p in parts])
            check(cid, "a secret file's value is read stripped", job._secret("k") == "value")
            check(
                cid,
                "an empty secret stops the job",
                isinstance(_outcome(partial(job._secret, "e")), SystemExit),
            )
        finally:
            job.Path = orig


# -- faults: each must turn the suite RED --------------------------------------------------------

IDENTITIES = ROOT / "infra" / "internal" / "seaweedfs" / "upload-s3-identity.json"
FAULTS: list[tuple[Path, str, str, str]] = [
    (
        IDENTITIES,
        "the upload reader identity may write",
        r'"actions": \["Read:sovra-uploads", "List:sovra-uploads"\]',
        '"actions": ["Read:sovra-uploads", "Write:sovra-uploads", "List:sovra-uploads"]',
    ),
    (
        IDENTITIES,
        "the upload identity loses its credentials",
        r'"credentials": \[\{"accessKey": "@UPLOAD_API_ACCESS_KEY@", "secretKey": "@UPLOAD_API_SECRET_KEY@"\}\]',
        '"credentials": []',
    ),
    (
        MAIN,
        "the start check is not called",
        r"\n    require_upload_endpoint_in_boundary\(os\.environ\.get\(\"SOVRA_UPLOAD_S3_ENDPOINT\"\), boundary\)\n",
        "\n",
    ),
    (
        MAIN,
        "the start check is given no boundary",
        r"require_upload_endpoint_in_boundary\(os\.environ\.get\(\"SOVRA_UPLOAD_S3_ENDPOINT\"\), boundary\)",
        'require_upload_endpoint_in_boundary(os.environ.get("SOVRA_UPLOAD_S3_ENDPOINT"), None)',
    ),
    (
        MODULE,
        "the upload surface is training",
        r'UPLOAD_SURFACE = "data"',
        'UPLOAD_SURFACE = "training"',
    ),
    (
        MODULE,
        "an unparseable endpoint passes the start check",
        r"    except ValueError:\n        raise UploadEndpointNotPermittedError\(\) from None\n",
        "    except ValueError:\n        return\n",
    ),
    (
        MODULE,
        "presign_part_urls signs for any host",
        r"    if enforced is not None and not _endpoint_declared\(",
        "    if False and not _endpoint_declared(",
    ),
    (
        MODULE,
        "presign_part_urls ignores the process boundary",
        r"enforced = runtime_private_boundary\(\) if boundary is _FROM_ENVIRONMENT else boundary",
        "enforced = None if boundary is _FROM_ENVIRONMENT else boundary",
    ),
    (
        MODULE,
        "the declared check compares the host only",
        r'    url = f"\{endpoint\.base_url\}/"\n',
        '    url = f"{endpoint.base_url}/"\n    return any(e.host == endpoint.host for s in boundary.surfaces.values() for e in s)\n',
    ),
    (
        COMPACT_BOUNDARY,
        "boundary.json drops the upload store from data",
        r',\n      \{"name": "upload-store", "scheme": "https", "host": "seaweedfs-upload", "port": 8333, "network": "10\.231\.5\.0/24"\}',
        "",
    ),
    (
        COMPOSE,
        "the web UI's upload origin is another port",
        r"NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:8333",
        "NEXT_PUBLIC_UPLOAD_ORIGIN: https://seaweedfs-upload:9333",
    ),
    (
        HELM_FACTORY,
        "the chart's API endpoint is plain http",
        r'printf "https://%s:%v" \$up\.host \$up\.port',
        'printf "http://%s:%v" $up.host $up.port',
    ),
]


def run_faults() -> None:
    this = Path(__file__).resolve()
    originals = {p: p.read_text(encoding="utf-8") for p, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement, originals[path], count=1)
            check("FTF-R008-P2C-U-FAULT", f"fault pattern matches: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(this)],
                    env={
                        **os.environ,
                        "FTFR008P2CU_SUITE_FAULT": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-R008-P2C-U-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            if path.read_text(encoding="utf-8") != text:
                path.write_text(text, encoding="utf-8")


def main() -> int:
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    try:
        test_require()
        test_start()
        test_presign()
        test_manifests()
        test_inventory()
        test_cors_job()
        if os.environ.get("FTFR008P2CU_SUITE_FAULT") != "1" and not FAILURES and not MUTANT:
            run_faults()
    except _Stop:
        pass
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-R008-P2c-U: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-R008-P2c-U: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
