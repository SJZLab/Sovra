#!/usr/bin/env python3
"""FTF-H027-P4b -- every remaining real outbound call goes through the declared boundary.

No DB. Real loopback sockets. Criterion ids:
  FTF-H027-P4B-I  the `identity` surface (FTF-0901 `source`), OIDC token/refresh/JWKS routed,
                  a refusal fails the login closed with identity_provider_outside_boundary
  FTF-H027-P4B-G  guarded_fetch_in_boundary and the two artifact transports routed
                  (private S3 resolver on `registry`, base artifact loading on `training`)
  FTF-H027-P4B-P  the training object-store probe routed; a refusal is object_store_outside_boundary
  FTF-H027-P4B-D  dataset_object_source: a refusal is a typed refusal, never "storage failed"
  FTF-H027-P4B-T  the plain (no boundary) storage path no longer accepts a truncated stream
  FTF-H027-P4B-E  the FTF-0909 report shows the boundary as a not-run probe either way
  FTF-H027-P4B-FAULT  each guard mutated in the real modules turns this suite RED

Run: uv run python3 tests/tasks/test_ftf_h027_p4b.py
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
import packages.security.zero_egress_qualification_report as zeq  # noqa: E402
from packages.security.outbound_guard import OutboundGuardError  # noqa: E402
from packages.security.privacy_boundary import (  # noqa: E402
    BOUNDARY_SURFACES,
    SURFACE_TO_EFFECT_SURFACE,
    guarded_fetch_in_boundary,
    load_private_boundary,
    parse_private_boundary,
)
from packages.security.security_profile_enforcement import RouteBlockedByProfileError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402
from workers.training import base_artifact_loading, object_store_probe  # noqa: E402
from workers.training.nvidia_environment_validation import ObjectStoreFailure  # noqa: E402

from app.artifacts import private_s3_artifact_resolver as s3_resolver  # noqa: E402
from app.auth import oidc_login  # noqa: E402
from app.datasets import dataset_object_source as dos  # noqa: E402
from app.datasets.direct_object_storage_upload import UploadStorageUnavailableError  # noqa: E402
from app.services.storage_semantics_client import (  # noqa: E402
    S3Client,
    S3Credentials,
    S3Endpoint,
    S3Error,
)

FAILURES: list[str] = []
# `scripts/mutation_gate.py` edits the real modules in place and re-runs this file once per
# mutant; the self-injected faults below would race that and only repeat its work, so they
# step aside there (the FTF-0616-F1 / FTF-0617 precedent).
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _err(fn: Any) -> BaseException | None:
    try:
        result = fn()
        if hasattr(result, "__next__"):
            list(result)
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


class _State:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.mode = "ok"


def _server(host: str) -> tuple[int, _State]:
    state = _State()
    body = json.dumps({"id_token": "x.y.z", "keys": []}).encode()

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            state.requests.append((self.command, self.path))
            if state.mode == "truncate":
                self.send_response(200)
                self.send_header("Content-Length", "5000")
                self.end_headers()
                self.wfile.write(b"x" * 100)
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", '"e"')
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = _handle  # noqa: N815
        do_POST = _handle  # noqa: N815
        do_PUT = _handle  # noqa: N815
        do_DELETE = _handle  # noqa: N815
        do_HEAD = _handle  # noqa: N815

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer((host, 0), Handler)
    server.handle_error = lambda *_a: None  # type: ignore[method-assign]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


PORT_A, STATE_A = _server("127.0.0.1")  # declared
PORT_X, STATE_X = _server("127.0.0.2")  # never declared


def _ep(name: str, port: int) -> dict:
    return {
        "name": name,
        "scheme": "http",
        "host": "127.0.0.1",
        "port": port,
        "network": "127.0.0.1/32",
    }


def _boundary(**surface_ports: int) -> Any:
    surfaces: dict[str, list] = {s: [] for s in BOUNDARY_SURFACES}
    for surface, port in surface_ports.items():
        surfaces[surface] = [_ep(f"{surface}-ep", port)]
    return parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4b-test",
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
    """Installs `boundary` as the process boundary (env + cache) for a block."""

    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        os.environ["SOVRA_PRIVATE_BOUNDARY"] = "installed-by-test"
        pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
        pb._RUNTIME.clear()


def test_identity_surface() -> None:
    check("FTF-H027-P4B-I", "identity is a boundary surface", "identity" in BOUNDARY_SURFACES)
    check(
        "FTF-H027-P4B-I",
        "identity is policed as FTF-0901 source",
        SURFACE_TO_EFFECT_SURFACE["identity"] == "source",
    )
    committed = load_private_boundary(ROOT / "infra" / "policies" / "private_data_plane.yaml")
    check(
        "FTF-H027-P4B-I",
        "the committed manifest declares the identity surface (empty)",
        committed.surfaces["identity"] == (),
    )
    a = _boundary(identity=PORT_A)
    b = _boundary(source=PORT_A)
    check(
        "FTF-H027-P4B-I",
        "identity endpoints are bound into the digest, apart from source",
        a.digest != b.digest,
    )


def _settings(port: int, host: str = "127.0.0.1") -> Any:
    base = f"http://{host}:{port}"
    return oidc_login.OidcSettings(
        issuer=base,
        client_id="c",
        client_secret_ref="r",
        redirect_uri="https://app/cb",
        authorization_endpoint=f"{base}/authorize",
        token_endpoint=f"{base}/token",
        jwks_uri=f"{base}/jwks",
        session_signing_key_secret_ref="k",
        allowed_origin="https://app",
        post_login_redirect_path="/",
        session_ttl_seconds=600,
    )


def test_oidc() -> None:
    check(
        "FTF-H027-P4B-I",
        "every OIDC call defaults to the identity-provider opener",
        all(
            inspect.signature(fn).parameters["http_opener"].default
            is oidc_login.identity_provider_opener
            for fn in (
                oidc_login.exchange_code_for_tokens,
                oidc_login.exchange_refresh_token,
                oidc_login.fetch_jwks,
                oidc_login.build_oidc_login_router,
            )
        ),
    )
    before = len(STATE_A.requests)
    payload = oidc_login.exchange_code_for_tokens(
        _settings(PORT_A), code="c", code_verifier="v", client_secret="s"
    )
    check(
        "FTF-H027-P4B-I",
        "without a boundary the token exchange works as before",
        payload["id_token"] == "x.y.z" and len(STATE_A.requests) == before + 1,
    )
    with _ProcessBoundary(_boundary(identity=PORT_A)):
        payload = oidc_login.exchange_code_for_tokens(
            _settings(PORT_A), code="c", code_verifier="v", client_secret="s"
        )
        jwks = oidc_login.fetch_jwks(_settings(PORT_A).jwks_uri)
        refreshed = oidc_login.exchange_refresh_token(
            _settings(PORT_A), refresh_token="r", client_secret="s"
        )
        check(
            "FTF-H027-P4B-I",
            "a declared identity provider serves token, JWKS and refresh",
            payload["id_token"] == "x.y.z"
            and jwks["keys"] == []
            and refreshed["id_token"] == "x.y.z"
            and STATE_A.requests[-1] == ("POST", "/token"),
        )
    x_before = len(STATE_X.requests)
    for boundary, settings, why in (
        (_boundary(identity=PORT_A), _settings(PORT_X, "127.0.0.2"), "undeclared identity host"),
        (_boundary(data=PORT_A), _settings(PORT_A), "the endpoint declared only on data"),
        (_boundary(source=PORT_A), _settings(PORT_A), "the endpoint declared only on source"),
    ):
        with _ProcessBoundary(boundary):
            for name, call in (
                (
                    "token",
                    lambda s=settings: oidc_login.exchange_code_for_tokens(
                        s, code="c", code_verifier="v", client_secret="s"
                    ),
                ),
                (
                    "refresh",
                    lambda s=settings: oidc_login.exchange_refresh_token(
                        s, refresh_token="r", client_secret="s"
                    ),
                ),
                ("jwks", lambda s=settings: oidc_login.fetch_jwks(s.jwks_uri)),
            ):
                e = _err(call)
                check(
                    "FTF-H027-P4B-I",
                    f"{why}: {name} fails closed, typed",
                    isinstance(e, oidc_login.TokenValidationError)
                    and e.reason == "identity_provider_outside_boundary"
                    and e.__cause__ is None,
                )
    check(
        "FTF-H027-P4B-I",
        "the undeclared identity host received nothing",
        len(STATE_X.requests) == x_before,
    )
    e = _err(lambda: oidc_login.fetch_jwks("http://127.0.0.1:1/jwks"))
    check(
        "FTF-H027-P4B-I",
        "an ordinary connection failure is not reported as a boundary refusal",
        not isinstance(e, oidc_login.TokenValidationError),
    )
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path[:0]=[{api!r}]\n"
            "from app.auth import oidc_login\n"
            "print('packages.security.privacy_boundary' in sys.modules)".format(
                api=str(ROOT / "apps" / "api")
            ),
        ],
        env={k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"},
        capture_output=True,
        text=True,
    )
    check(
        "FTF-H027-P4B-I",
        "oidc_login imports without the boundary package when unset",
        probe.returncode == 0 and probe.stdout.split() == ["False"],
    )


def test_guarded() -> None:
    policy = ConnectionPolicy(
        name="t",
        allowed_schemes=frozenset({"http"}),
        allowed_ports=frozenset({PORT_A, PORT_X}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    )
    url = f"http://127.0.0.1:{PORT_A}/bucket/model.bin"
    r = guarded_fetch_in_boundary(url, policy, surface="registry")
    check(
        "FTF-H027-P4B-G",
        "without a boundary it is FTF-H006 guarded_fetch",
        r.status == 200 and r.final_url == url,
    )
    e = _err(
        lambda: guarded_fetch_in_boundary(
            f"http://127.0.0.2:{PORT_X}/x", policy, surface="registry"
        )
    )
    check(
        "FTF-H027-P4B-G",
        "without a boundary H006 still refuses an unlisted private address",
        type(e) is OutboundPolicyError,
    )
    with _ProcessBoundary(_boundary(registry=PORT_A)):
        before = len(STATE_A.requests)
        r = guarded_fetch_in_boundary(
            url,
            policy,
            surface="registry",
            method="GET",
            headers={"x-amz-date": "d", "Host": "evil"},
            timeout=5,
        )
        check(
            "FTF-H027-P4B-G",
            "a declared registry endpoint returns a GuardedResponse",
            r.status == 200
            and r.final_url == url
            and r.body.startswith(b"{")
            and len(STATE_A.requests) == before + 1
            and r.headers.get("ETag") == '"e"',
        )
        x_before = len(STATE_X.requests)
        policy_x = ConnectionPolicy(
            name="t",
            allowed_schemes=frozenset({"http"}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
        )
        e = _err(
            lambda: guarded_fetch_in_boundary(
                f"http://127.0.0.2:{PORT_X}/x", policy_x, surface="registry"
            )
        )
        check(
            "FTF-H027-P4B-G",
            "an undeclared host is an H006 policy refusal, no connection",
            type(e) is OutboundPolicyError
            and len(STATE_X.requests) == x_before
            and e.__cause__ is None,
        )
        e = _err(lambda: guarded_fetch_in_boundary(url, policy, surface="training"))
        check(
            "FTF-H027-P4B-G",
            "the registry endpoint on the training surface is refused",
            type(e) is OutboundPolicyError,
        )
        https_only = ConnectionPolicy(name="t", allowed_ports=frozenset({PORT_A}))
        e = _err(lambda: guarded_fetch_in_boundary(url, https_only, surface="registry"))
        check(
            "FTF-H027-P4B-G",
            "the caller's own H006 policy still shapes the URL",
            type(e) is OutboundPolicyError and len(STATE_A.requests) == before + 1,
        )
        https_listed = ConnectionPolicy(
            name="t",
            allowed_ports=frozenset({PORT_A}),
            explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
        )
        e = _err(lambda: guarded_fetch_in_boundary(url, https_listed, surface="registry"))
        check(
            "FTF-H027-P4B-G",
            "the URL shape alone (scheme) is enough for a refusal, with the address allowed",
            type(e) is OutboundPolicyError and len(STATE_A.requests) == before + 1,
        )
        STATE_A.mode = "truncate"
        try:
            e = _err(lambda: guarded_fetch_in_boundary(url, policy, surface="registry"))
        finally:
            STATE_A.mode = "ok"
        check(
            "FTF-H027-P4B-G",
            "a truncated artifact is an H006 transport failure, never data",
            type(e) is OutboundGuardError and e.__cause__ is None,
        )
        e = _err(lambda: s3_resolver._fetch_in_boundary(url, policy))
        check(
            "FTF-H027-P4B-G",
            "the private S3 resolver's default fetch uses the registry surface",
            e is None,
        )
        e = _err(lambda: base_artifact_loading._fetch_in_boundary(url, policy))
        check(
            "FTF-H027-P4B-G",
            "base artifact loading's default fetch uses the training surface",
            type(e) is OutboundPolicyError,
        )
    with _ProcessBoundary(_boundary(training=PORT_A)):
        check(
            "FTF-H027-P4B-G",
            "base artifact loading reaches a declared training endpoint",
            base_artifact_loading._fetch_in_boundary(url, policy).status == 200,
        )
    defaults = [
        p.default
        for fn in (
            s3_resolver.resolve_private_s3_object,
            s3_resolver.resolve_and_verify_private_s3_artifact,
        )
        for p in inspect.signature(fn).parameters.values()
        if p.name == "fetch"
    ]
    check(
        "FTF-H027-P4B-G",
        "the resolver's public entry points default to the boundary fetch",
        defaults == [s3_resolver._fetch_in_boundary] * 2,
    )
    from workers.training import training_job_preparation as tjp

    tjp_defaults = [
        p.default
        for p in inspect.signature(tjp.prepare_training_job).parameters.values()
        if p.name == "fetch"
    ]
    check(
        "FTF-H027-P4B-G",
        "training job preparation passes the boundary fetch down by default",
        tjp_defaults == [base_artifact_loading._fetch_in_boundary],
    )
    from workers.training import auto_input_recording

    air_defaults = [
        p.default
        for fn in vars(auto_input_recording).values()
        if inspect.isfunction(fn) and fn.__module__ == auto_input_recording.__name__
        for p in inspect.signature(fn).parameters.values()
        if p.name == "fetch" and p.default is not inspect.Parameter.empty
    ]
    check(
        "FTF-H027-P4B-G",
        "AUTO-input recording verifies the base artifact through the boundary fetch by default",
        bool(air_defaults) and set(air_defaults) == {base_artifact_loading._fetch_in_boundary},
    )
    bal_defaults = [
        p.default
        for fn in vars(base_artifact_loading).values()
        if inspect.isfunction(fn) and fn.__module__ == base_artifact_loading.__name__
        for p in inspect.signature(fn).parameters.values()
        if p.name == "fetch" and p.default is not inspect.Parameter.empty
    ]
    check(
        "FTF-H027-P4B-G",
        "base artifact loading's fetch defaults are all the boundary fetch",
        bool(bal_defaults)
        and all(d is base_artifact_loading._fetch_in_boundary for d in bal_defaults),
    )


def test_probe() -> None:
    client = object_store_probe.S3ProbeClient(
        scheme="http",
        host="127.0.0.1",
        port=PORT_A,
        region="us-east-1",
        access_key="a",
        secret_key="s",
        timeout_seconds=5,
    )
    before = len(STATE_A.requests)
    client.request("GET", "bucket", "k")
    check(
        "FTF-H027-P4B-P",
        "without a boundary the probe works as before",
        len(STATE_A.requests) == before + 1,
    )
    with _ProcessBoundary(_boundary(training=PORT_A)):
        client.request("GET", "bucket", "k")
        check(
            "FTF-H027-P4B-P",
            "a declared training object store is reached through the boundary",
            len(STATE_A.requests) == before + 2,
        )
    with _ProcessBoundary(_boundary(data=PORT_A)):
        probe = object_store_probe.S3RoundTripProbe(client=client, bucket="bucket")
        e = _err(lambda: probe.round_trip("k", b"body"))
        check(
            "FTF-H027-P4B-P",
            "an object store not declared on training is a typed refusal",
            isinstance(e, ObjectStoreFailure)
            and e.code == "object_store_outside_boundary"
            and e.__cause__ is None,
        )
        check(
            "FTF-H027-P4B-P",
            "the refused probe opened no connection",
            len(STATE_A.requests) == before + 2,
        )
    res = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.path[:0]=[{str(ROOT)!r}]\n"
            "import workers.training.object_store_probe\n"
            "print('packages.security.privacy_boundary' in sys.modules)",
        ],
        env={k: v for k, v in os.environ.items() if k != "SOVRA_PRIVATE_BOUNDARY"},
        capture_output=True,
        text=True,
    )
    check(
        "FTF-H027-P4B-P",
        "the probe imports without the boundary package when unset",
        res.returncode == 0 and res.stdout.split() == ["False"],
    )


class _RefusingClient:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def stream_object_windows(self, bucket: str, key: str, **_k: Any) -> Any:
        raise self.exc
        yield b""  # pragma: no cover


class _Storage:
    def __init__(self, client: Any) -> None:
        self.client = client
        self.bucket = "b"


def test_dataset_source() -> None:
    for exc, why in (
        (RouteBlockedByProfileError("x"), "FTF-0901 refusal"),
        (pb.DestinationOutsideBoundaryError("x"), "boundary refusal"),
        (pb.ResolvedOutsideBoundaryError("x"), "rebinding refusal"),
    ):
        storage: Any = _Storage(_RefusingClient(exc))
        e = _err(lambda st=storage: dos._stream(st, "k", 10))
        check(
            "FTF-H027-P4B-D",
            f"{why} is DatasetStorageOutsideBoundaryError",
            type(e) is dos.DatasetStorageOutsideBoundaryError and e.__cause__ is None,
        )
        check(
            "FTF-H027-P4B-D",
            f"{why} is never an outage",
            not isinstance(e, UploadStorageUnavailableError),
        )
    outage_storage: Any = _Storage(_RefusingClient(OSError("reset")))
    e = _err(lambda: dos._stream(outage_storage, "k", 10))
    check(
        "FTF-H027-P4B-D",
        "a real transport failure stays an outage",
        type(e) is UploadStorageUnavailableError,
    )
    check(
        "FTF-H027-P4B-D",
        "the refusal carries a stable code",
        dos.DatasetStorageOutsideBoundaryError.code == "storage_outside_boundary",
    )


def test_plain_truncation() -> None:
    client = S3Client(
        S3Endpoint("http", "127.0.0.1", PORT_A), S3Credentials("a", "s"), boundary=None
    )
    STATE_A.mode = "truncate"
    try:
        e = _err(lambda: client.stream_object("b", "k", chunk_size=64))
    finally:
        STATE_A.mode = "ok"
    check(
        "FTF-H027-P4B-T",
        "plain path: a stream cut before Content-Length is S3Error ShortRead",
        type(e) is S3Error and e.code == "ShortRead",
    )
    whole = b"".join(client.stream_object("b", "k", chunk_size=7))
    check(
        "FTF-H027-P4B-T",
        "plain path: a complete stream is still accepted",
        whole.startswith(b"{") and len(whole) > 10,
    )


def test_report() -> None:
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    probes = zeq._probes_for_this_build()
    spec = probes["private_boundary_enforced"]
    check(
        "FTF-H027-P4B-E",
        "unset: the boundary probe is not runnable, reason 'not enforced'",
        not spec.runnable and spec.not_run_reason.startswith("private boundary not enforced"),
    )
    check(
        "FTF-H027-P4B-E",
        "identity is its own surface, apart from dataset sources",
        "identity" in spec.surfaces and "source" in spec.surfaces,
    )
    os.environ["SOVRA_PRIVATE_BOUNDARY"] = "x"
    try:
        spec_set = zeq._probes_for_this_build()["private_boundary_enforced"]
    finally:
        del os.environ["SOVRA_PRIVATE_BOUNDARY"]
    check(
        "FTF-H027-P4B-E",
        "set: still not run (no per-deployment evidence), never qualified",
        not spec_set.runnable and "configured" in spec_set.not_run_reason,
    )
    check(
        "FTF-H027-P4B-E",
        "the static table is unchanged by a build",
        zeq.PROBES["private_boundary_enforced"].not_run_reason.startswith("private boundary not"),
    )


MODULES = {
    "boundary": ROOT / "packages" / "security" / "privacy_boundary.py",
    "oidc": ROOT / "apps" / "api" / "app" / "auth" / "oidc_login.py",
    "probe": ROOT / "workers" / "training" / "object_store_probe.py",
    "dos": ROOT / "apps" / "api" / "app" / "datasets" / "dataset_object_source.py",
    "client": ROOT / "apps" / "api" / "app" / "services" / "storage_semantics_client.py",
    "report": ROOT / "packages" / "security" / "zero_egress_qualification_report.py",
    "resolver": ROOT / "apps" / "api" / "app" / "artifacts" / "private_s3_artifact_resolver.py",
    "bal": ROOT / "workers" / "training" / "base_artifact_loading.py",
    "tjp": ROOT / "workers" / "training" / "training_job_preparation.py",
    "air": ROOT / "workers" / "training" / "auto_input_recording.py",
}
FAULTS: list[tuple[str, str, str, str]] = [
    (
        "air",
        "AUTO-input recording overrides the routing with plain guarded_fetch",
        r"    fetch: FetchFn = _fetch_in_boundary,",
        "    fetch: FetchFn = __import__("
        "'packages.security.outbound_guard', fromlist=['x']).guarded_fetch,",
    ),
    (
        "tjp",
        "job preparation overrides the routing with plain guarded_fetch",
        r"    fetch: Callable\[\.\.\., GuardedResponse\] = _fetch_in_boundary,",
        "    fetch: Callable[..., GuardedResponse] = __import__("
        "'packages.security.outbound_guard', fromlist=['x']).guarded_fetch,",
    ),
    ("boundary", "identity policed as data", r'"identity": "source",', '"identity": "data",'),
    ("oidc", "identity opener uses the data surface", r'surface="identity",', 'surface="data",'),
    (
        "oidc",
        "boundary refusal escapes untyped",
        r"        if _is_boundary_refusal\(exc\):\n"
        r"            raise _outside_boundary\(\) from None",
        "        if False:\n            raise _outside_boundary() from None",
    ),
    (
        "oidc",
        "identity opener ignores the boundary",
        r"    if _BOUNDARY_MODULE not in sys\.modules and "
        r'"SOVRA_PRIVATE_BOUNDARY" not in os\.environ:',
        "    if True:",
    ),
    (
        "boundary",
        "guarded fetch ignores the process boundary",
        r"    boundary = runtime_private_boundary\(\)\n"
        r"    if boundary is None:\n        return guarded_fetch",
        "    boundary = None\n    if boundary is None:\n        return guarded_fetch",
    ),
    ("boundary", "caller's H006 policy skipped", r"    validate_url_shape\(url, policy\)\n", ""),
    (
        "boundary",
        "refusal reported as an outage",
        r"        raise OutboundPolicyError\("
        r'"destination is outside the declared private boundary"\)',
        '        raise OutboundGuardError("destination is outside the declared private boundary")',
    ),
    ("resolver", "resolver uses the training surface", r'surface="registry"', 'surface="training"'),
    (
        "bal",
        "artifact loading uses the registry surface",
        r'surface="training"',
        'surface="registry"',
    ),
    (
        "probe",
        "probe ignores the boundary",
        r"    if _BOUNDARY_MODULE not in sys\.modules and _BOUNDARY_ENV_VAR not in os\.environ:",
        "    if True:",
    ),
    (
        "probe",
        "probe refusal labelled unreachable",
        r'"object_store_outside_boundary", "not a declared training endpoint"',
        '"object_store_unreachable", "not a declared training endpoint"',
    ),
    (
        "dos",
        "refusal labelled storage failed",
        r"    except \(PrivacyBoundaryError, SecurityProfileEnforcementError\):\n"
        r"        raise DatasetStorageOutsideBoundaryError\(",
        "    except (PrivacyBoundaryError, SecurityProfileEnforcementError):\n"
        "        raise UploadStorageUnavailableError(",
    ),
    (
        "client",
        "plain path accepts a truncated stream",
        r"        if declared is not None and received != declared:",
        "        if False:",
    ),
    (
        "report",
        "configured boundary reported as not enforced",
        r'    if "SOVRA_PRIVATE_BOUNDARY" in os\.environ:\n'
        r'        probes\["private_boundary_enforced"\]',
        '    if False:\n        probes["private_boundary_enforced"]',
    ),
]


def run_faults() -> None:
    originals = {k: p.read_text(encoding="utf-8") for k, p in MODULES.items()}
    try:
        for key, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(
                pattern, replacement.replace("\\", "\\\\"), originals[key], count=1
            )
            check("FTF-H027-P4B-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            MODULES[key].write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4B_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
            finally:
                MODULES[key].write_text(originals[key], encoding="utf-8")
            check(
                "FTF-H027-P4B-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for key, text in originals.items():
            MODULES[key].write_text(text, encoding="utf-8")
    for key, text in originals.items():
        check(
            "FTF-H027-P4B-FAULT",
            f"restored byte-identical: {key}",
            MODULES[key].read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    pb._RUNTIME.clear()
    test_identity_surface()
    test_oidc()
    test_guarded()
    test_probe()
    test_dataset_source()
    test_plain_truncation()
    test_report()
    if os.environ.get("FTFH027P4B_SUITE_FAULT") != "1" and not FAILURES and not UNDER_MUTATION_GATE:
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4b: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4b: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
