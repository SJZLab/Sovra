#!/usr/bin/env python3
"""FTF-0801-P1 -- the Temporal foundation: the pinned SDK, the content-free data converter, the
Factory's one Temporal client, `check-temporal`, and the compact placement's client certificates.

Control-plane rulings (design approved; compose option A with conditions 1-4):

  sdk          workers/workflow pins temporalio==1.37.0 exactly; uv.lock holds that version with a
               sha256 for each wheel and a manylinux (glibc) wheel for x86_64 and aarch64, the
               Factory image's libc; the image installs it (`uv sync --frozen ... --all-packages`)
  converter    the only payload converter is Temporal's null encoding plus the content-free one: a
               `ContentFree` value of a registered schema round-trips; a str, dict, bytes, an
               unregistered schema or a schema reused under another field set is refused; a
               failure carries its stable code only (no message, stack trace, cause or details)
  client       settings fail closed with typed codes (address, namespace, mTLS files, token
               role); TLS is always on with the client certificate; a configured token role is
               minted and a mint failure is `temporal_token_unavailable`, never a connection
               without it; with a private boundary the address is admitted on `history` before any
               socket and only the validated address is dialled with the declared name as the TLS
               server name (undeclared: `temporal_not_permitted`; unresolved:
               `temporal_unreachable`)
  mint         `mint_identity_token(role)` reads `identity/oidc/token/<role>` for a lower-case role
               only (anything else is refused before a request) and returns the token only from an
               answer that carries a non-empty string token
  cli          `python -m workers.workflow check-temporal` prints `temporal_ok namespace=<n>` (0)
               or `temporal_refused code=<code>` (2), nothing else
  issued       (condition 2) temporal-tls issues exactly three client certificates, one per
               caller: sovra-factory (uid 10001), sovra-workflow (uid 10001), sovra-temporal-admin
               (uid 1000), each key 0600 and owned by its caller; the CA key is deleted; the
               workflow volume is mounted only by temporal-tls and workflow-worker, the admin
               volume only by temporal-tls and temporal-namespace, the Factory volume only by
               temporal-tls; each caller runs as its certificate's owner; no other service mounts
               any Temporal client volume
  disclosed    (condition 4) the runbook and this proof state it plainly: the compact placement has
               no per-namespace permission claims, so any holder of a client certificate is a full
               client, bounded only by the pinned issued set
  live         (condition 3) the live placement test checks, against the running Temporal: the
               worker's own certificate answered (`check-temporal` -> temporal_ok namespace=sovra),
               no certificate refused, plaintext refused, a certificate from another CA refused

DISCLOSED (condition 4): the compact placement has no per-namespace permission claims, so any
holder of a client certificate is a full client; access is bounded by the issued set pinned here.

Criterion ids FTF-0801-P1-SDK, -CONVERTER, -CLIENT, -MINT, -CLI, -ISSUED, -DISCLOSED, -LIVE.
Self-injected faults (FAULTS) must each turn it RED. Faults act on in-memory copies only: no file
is changed.
Run directly: uv run python3 tests/tasks/test_ftf_0801_p1.py
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import socket
import sys
import tempfile
import tomllib
import unittest.mock
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security.workflow_payload_policy import (  # noqa: E402
    PayloadField,
    PayloadRefusedError,
    PayloadSchema,
)
from temporalio.api.common.v1 import Payload  # noqa: E402
from temporalio.api.failure.v1 import Failure  # noqa: E402
from temporalio.converter import (  # noqa: E402
    CompositePayloadConverter,
    DataConverter,
    DefaultPayloadConverter,
)
from temporalio.exceptions import ApplicationError  # noqa: E402
from workers.workflow import __main__ as cli  # noqa: E402
from workers.workflow import client as wfc  # noqa: E402
from workers.workflow import content_free as cf  # noqa: E402

FAILURES: list[str] = []

COMPOSE = ROOT / "infra" / "internal" / "compose.yaml"
TLS_SH = ROOT / "infra" / "internal" / "temporal" / "tls.sh"
NAMESPACE_SH = ROOT / "infra" / "internal" / "temporal" / "namespace.sh"
RUNBOOK = ROOT / "infra" / "internal" / "README.md"
PLACEMENT = ROOT / "tests" / "integration" / "test_internal_placement.py"
MANIFEST = ROOT / "infra" / "internal" / "boundary.json"
WF_PYPROJECT = ROOT / "workers" / "workflow" / "pyproject.toml"
ROOT_PYPROJECT = ROOT / "pyproject.toml"
LOCK = ROOT / "uv.lock"
DOCKERFILE = ROOT / "infra" / "internal" / "factory" / "Dockerfile"

SDK_PIN = "temporalio==1.37.0"
SDK_VERSION = "1.37.0"
# (volume, mount directory in temporal-tls, CN, owner uid:gid) -- the whole issued set.
ISSUED = {
    ("temporal_tls_factory", "/tls/factory", "sovra-factory", "10001:10001"),
    ("temporal_tls_workflow", "/tls/workflow", "sovra-workflow", "10001:10001"),
    ("temporal_tls_admin", "/tls/admin", "sovra-temporal-admin", "1000:1000"),
}
# volume -> the services (besides temporal-tls) that may mount it, and where
CALLERS: dict[str, dict[str, str]] = {
    "temporal_tls_factory": {},
    "temporal_tls_workflow": {"workflow-worker": "/etc/sovra/temporal-client"},
    "temporal_tls_admin": {"temporal-namespace": "/etc/sovra/temporal-admin"},
}
# The server certificate's extended key usage includes clientAuth, so its volume is client
# material too: only the issuer and the server mount it.
SERVER_VOLUME_HOLDERS = frozenset({"temporal-tls", "temporal"})
_REAL_TLS = wfc.TLSConfig
DISCLOSURE = "The compact placement has no per-namespace permission claims."
DISCLOSURE_RULE = "any holder of a client certificate the compact CA issued is a full client"


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"[{cid}] {description}")
        print(f"FAIL [{cid}] {description}")
    else:
        print(f"ok   [{cid}] {description}")


# --- sdk -------------------------------------------------------------------------------------


def sdk_problems(wf_pyproject: str, root_pyproject: str, lock: str, dockerfile: str) -> list[str]:
    found: list[str] = []
    deps = tomllib.loads(wf_pyproject).get("project", {}).get("dependencies", [])
    if SDK_PIN not in deps:
        found.append(f"workers/workflow does not pin {SDK_PIN} exactly ({deps})")
    members = tomllib.loads(root_pyproject).get("tool", {}).get("uv", {}).get("workspace", {})
    if "workers/workflow" not in members.get("members", []):
        found.append("workers/workflow is not a workspace member")
    packages = [p for p in tomllib.loads(lock).get("package", []) if p.get("name") == "temporalio"]
    if [p.get("version") for p in packages] != [SDK_VERSION]:
        found.append(f"uv.lock holds temporalio {[p.get('version') for p in packages]}")
    wheels = packages[0].get("wheels", []) if packages else []
    if not wheels or not all(
        re.fullmatch(r"sha256:[0-9a-f]{64}", w.get("hash", "")) for w in wheels
    ):
        found.append("a temporalio wheel has no sha256")
    for arch in ("x86_64", "aarch64"):
        if not any(f"manylinux_2_17_{arch}" in w.get("url", "") for w in wheels):
            found.append(f"no manylinux (glibc) {arch} wheel is locked")
    if "uv sync --frozen --no-dev --all-packages" not in dockerfile:
        found.append("the Factory image does not install every workspace package from the lock")
    return found


def test_sdk() -> None:
    found = sdk_problems(
        WF_PYPROJECT.read_text(encoding="utf-8"),
        ROOT_PYPROJECT.read_text(encoding="utf-8"),
        LOCK.read_text(encoding="utf-8"),
        DOCKERFILE.read_text(encoding="utf-8"),
    )
    check("FTF-0801-P1-SDK", f"the SDK is pinned, hashed and installed ({found})", found == [])
    import temporalio.bridge.temporal_sdk_bridge  # noqa: F401  -- the native core loads here

    check("FTF-0801-P1-SDK", "the SDK's native core loads on this platform", True)


# --- converter -------------------------------------------------------------------------------

JOB = PayloadSchema(
    "ftf0801p1_test_job",
    {
        "job_id": PayloadField("uuid"),
        "digest": PayloadField("sha256"),
        "attempt": PayloadField("count"),
        "gpu": PayloadField("bool"),
        "state": PayloadField("enum", values=("queued", "running")),
    },
)
JOB_FIELDS = {
    "job_id": "8f9c2b8e-4d1a-4c6e-9a51-2f6a1c0b7d3e",
    "digest": "a" * 64,
    "attempt": 2,
    "gpu": True,
    "state": "queued",
}
OTHER = PayloadSchema("ftf0801p1_test_job", {"job_id": PayloadField("uuid")})
# the registered fields plus one optional field: JOB_FIELDS encode under it, but it is not JOB
WIDER = PayloadSchema(
    "ftf0801p1_test_job", {**JOB.fields, "extra": PayloadField("count", required=False)}
)
CANARY = "CANARY-DO-NOT-USE-0801"


def converter_problems(make: Callable[[], DataConverter]) -> list[str]:
    found: list[str] = []
    cf.register_schema(JOB)
    conv = make()
    payloads = conv.payload_converter.to_payloads([cf.ContentFree(JOB, JOB_FIELDS)])
    back = conv.payload_converter.from_payloads(payloads, [cf.ContentFree])
    if back != [cf.ContentFree(JOB, JOB_FIELDS)]:
        found.append("a registered content-free value does not round-trip")
    if payloads[0].metadata.get("encoding") != cf.CONTENT_FREE_ENCODING.encode():
        found.append("the value is not stored in the content-free encoding")
    if conv.payload_converter.from_payloads(conv.payload_converter.to_payloads([None])) != [None]:
        found.append("None is not Temporal's null encoding")
    for label, value in (
        ("a string", CANARY),
        ("a dict", {"note": CANARY}),
        ("bytes", CANARY.encode()),
        ("a list", [CANARY]),
        (
            "an unregistered schema",
            cf.ContentFree(
                PayloadSchema("ftf0801p1_unreg", {"n": PayloadField("count")}), {"n": 1}
            ),
        ),
        (
            "a schema reused with other fields",
            cf.ContentFree(OTHER, {"job_id": JOB_FIELDS["job_id"]}),
        ),
        ("a free-text field", cf.ContentFree(JOB, {**JOB_FIELDS, "state": CANARY})),
    ):
        try:
            out = conv.payload_converter.to_payloads([value])
        except (PayloadRefusedError, RuntimeError, TypeError, ValueError):
            continue
        found.append(f"{label} was accepted ({CANARY in str(out)})")
    try:
        raise ValueError(f"secret path /data/{CANARY}")
    except ValueError as exc:
        failure = Failure()
        conv.failure_converter.to_failure(exc, conv.payload_converter, failure)
    text = str(failure)
    if CANARY in text or failure.stack_trace or failure.HasField("cause"):
        found.append("a failure carries its message, stack trace or cause")
    if (
        failure.message != "internal_error"
        or failure.application_failure_info.type != "internal_error"
    ):
        found.append(f"a failure is not its stable code ({failure.message!r})")
    if failure.HasField("encoded_attributes") or failure.application_failure_info.HasField(
        "details"
    ):
        found.append("a failure carries attributes or details")
    try:
        conv.payload_converter.to_payloads([cf.ContentFree(WIDER, JOB_FIELDS)])
        found.append("a value under another schema with the registered name was accepted")
    except PayloadRefusedError:
        pass
    for label, data in (("not ascii", b"\xff"), ("not an object", b"[]"), ("not json", b"{")):
        bad = Payload(metadata={"encoding": cf.CONTENT_FREE_ENCODING.encode()}, data=data)
        try:
            conv.payload_converter.from_payloads([bad], [cf.ContentFree])
            found.append(f"a forged envelope ({label}) was read")
        except PayloadRefusedError:
            pass
        except Exception as exc:
            found.append(f"a forged envelope ({label}) raised {type(exc).__name__}, not a refusal")
    for exc_in, retry_flag in (
        (ApplicationError("x", non_retryable=True), True),
        (ApplicationError("x", non_retryable=False), False),
        (ValueError("x"), False),
    ):
        failure = Failure()
        conv.failure_converter.to_failure(exc_in, conv.payload_converter, failure)
        if failure.application_failure_info.non_retryable != retry_flag:
            found.append(f"{type(exc_in).__name__} non_retryable={retry_flag} not kept")
    return found


def test_converter() -> None:
    found = converter_problems(cf.data_converter)
    check(
        "FTF-0801-P1-CONVERTER",
        f"only content-free values and codes reach history ({found})",
        found == [],
    )
    try:
        cf.register_schema(OTHER)
        reused = True
    except PayloadRefusedError:
        reused = False
    check(
        "FTF-0801-P1-CONVERTER",
        "a schema name cannot be re-registered with other fields",
        not reused,
    )
    refused = []
    for thing in ("ftf0801p1_test_job", {"job_id": "uuid"}, None):
        try:
            cf.register_schema(thing)  # type: ignore[arg-type]
        except PayloadRefusedError:
            refused.append(thing)
    check(
        "FTF-0801-P1-CONVERTER",
        f"only a PayloadSchema can be registered ({refused})",
        len(refused) == 3,
    )


# --- client ----------------------------------------------------------------------------------


@contextlib.contextmanager
def _env_files() -> Iterator[dict[str, str]]:
    with tempfile.TemporaryDirectory() as d:
        paths = {}
        for name, body in (("cert", b"CERT"), ("key", b"KEY"), ("ca", b"CA")):
            p = Path(d) / name
            p.write_bytes(body)
            paths[name] = str(p)
        yield {
            "SOVRA_TEMPORAL_ADDRESS": "temporal:7233",
            "SOVRA_TEMPORAL_NAMESPACE": "sovra",
            "SOVRA_TEMPORAL_TLS_CERT_FILE": paths["cert"],
            "SOVRA_TEMPORAL_TLS_KEY_FILE": paths["key"],
            "SOVRA_TEMPORAL_TLS_CA_FILE": paths["ca"],
        }


class _ProcessBoundary:
    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        if self.boundary is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
            pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def _boundary(**surfaces_in: list[dict[str, Any]]) -> pb.PrivateBoundary:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    doc = json.loads(MANIFEST.read_text(encoding="utf-8"))
    doc["surfaces"] = surfaces
    return pb.parse_private_boundary(doc)


def _connect(env: dict[str, str], resolve: dict[str, str] | None = None) -> tuple[str, Any]:
    """connect(env) with Client.connect captured; (outcome, captured call or code)."""
    calls: list[Any] = []

    async def fake_connect(target: str, **kwargs: Any) -> str:
        calls.append((target, kwargs))
        return "client"

    real = socket.getaddrinfo

    def getaddrinfo(host: Any, port: Any, *a: Any, **k: Any) -> Any:
        if resolve is not None and host in resolve:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolve[host], port))]
        if resolve is not None:
            raise socket.gaierror("no such name")
        return real(host, port, *a, **k)

    with (
        unittest.mock.patch.object(wfc.Client, "connect", fake_connect),
        unittest.mock.patch("socket.getaddrinfo", getaddrinfo),
    ):
        try:
            asyncio.run(wfc.connect(env))
        except wfc.TemporalClientError as exc:
            return "refused", exc.code
    return "connected", calls[0]


def _unloaded_boundary_problems() -> list[str]:
    """The boundary decides even before its module is imported: with the variable unset the
    client leaves the address alone and imports nothing; with it set, the module is imported and
    the address is admitted and pinned."""
    found: list[str] = []
    name = "packages.security.privacy_boundary"
    with _env_files() as env, tempfile.TemporaryDirectory() as d:
        manifest = Path(d) / "boundary.json"
        manifest.write_text(MANIFEST.read_text(encoding="utf-8"), encoding="utf-8")
        for with_var in (False, True):
            with unittest.mock.patch.dict(sys.modules), unittest.mock.patch.dict(os.environ):
                sys.modules.pop(name, None)
                os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
                if with_var:
                    os.environ[pb.BOUNDARY_ENV_VAR] = str(manifest)
                outcome, call = _connect(env, resolve={"temporal": "10.231.1.9"})
                imported = name in sys.modules
            if not with_var and (
                outcome,
                call[0] if outcome == "connected" else call,
                imported,
            ) != (
                "connected",
                "temporal:7233",
                False,
            ):
                found.append(
                    f"no boundary, module not loaded: {outcome} {call} imported={imported}"
                )
            if with_var and (outcome != "connected" or call[0] != "10.231.1.9:7233"):
                found.append(
                    f"a boundary set before its module loads is not applied ({outcome} {call})"
                )
    return found


def client_problems() -> list[str]:
    found: list[str] = []
    with _env_files() as env:
        for label, change, code in (
            ("no address", {"SOVRA_TEMPORAL_ADDRESS": ""}, "temporal_address_invalid"),
            (
                "a URL address",
                {"SOVRA_TEMPORAL_ADDRESS": "http://temporal:7233"},
                "temporal_address_invalid",
            ),
            (
                "port 65536",
                {"SOVRA_TEMPORAL_ADDRESS": "temporal:65536"},
                "temporal_address_invalid",
            ),
            (
                "an upper-case namespace",
                {"SOVRA_TEMPORAL_NAMESPACE": "Sovra"},
                "temporal_namespace_invalid",
            ),
            ("no certificate", {"SOVRA_TEMPORAL_TLS_CERT_FILE": ""}, "temporal_tls_unavailable"),
            (
                "a missing key file",
                {"SOVRA_TEMPORAL_TLS_KEY_FILE": "/no/such/key"},
                "temporal_tls_unavailable",
            ),
            ("no CA", {"SOVRA_TEMPORAL_TLS_CA_FILE": ""}, "temporal_tls_unavailable"),
            (
                "a bad token role",
                {"SOVRA_TEMPORAL_TOKEN_ROLE": "Role/x"},
                "temporal_token_role_invalid",
            ),
        ):
            got = _connect({**env, **change})
            if got != ("refused", code):
                found.append(f"{label}: {got[0]} {got[1] if got[0] == 'refused' else ''}")
        if _connect({**env, "SOVRA_TEMPORAL_ADDRESS": "temporal:65535"})[0] != "connected":
            found.append("port 65535 is refused")
        outcome, call = _connect(env)
        if outcome != "connected":
            found.append(f"a valid configuration is refused ({call})")
        else:
            target, kwargs = call
            tls = kwargs.get("tls")
            if target != "temporal:7233" or kwargs.get("namespace") != "sovra":
                found.append(f"the target is not the configured one ({target})")
            if (
                tls is None
                or tls is False
                or (tls.client_cert, tls.client_private_key, tls.server_root_ca_cert)
                != (b"CERT", b"KEY", b"CA")
            ):
                found.append("the connection is not mutual TLS with the configured files")
            if kwargs.get("api_key") is not None:
                found.append("a token is sent with no token role configured")
            if (
                not isinstance(kwargs.get("data_converter"), DataConverter)
                or kwargs["data_converter"].payload_converter_class is not cf.SovraPayloadConverter
            ):
                found.append("the connection does not carry the content-free converter")
        # token role: minted, or refused -- never a connection without it
        role_env = {**env, "SOVRA_TEMPORAL_TOKEN_ROLE": "temporal-sovra-write"}
        with (
            unittest.mock.patch.object(wfc, "mint_identity_token", return_value="tok") as mint,
            unittest.mock.patch.object(wfc.OpenBaoConfig, "from_env", return_value=object()),
        ):
            outcome, call = _connect(role_env)
        if (
            outcome != "connected"
            or call[1].get("api_key") != "tok"
            or mint.call_args.args != ("temporal-sovra-write",)
        ):
            found.append("a configured token role is not minted and presented")
        with (
            unittest.mock.patch.object(
                wfc, "mint_identity_token", side_effect=wfc.SecretManagerError("sealed")
            ),
            unittest.mock.patch.object(wfc.OpenBaoConfig, "from_env", return_value=object()),
        ):
            got = _connect(role_env)
        if got != ("refused", "temporal_token_unavailable"):
            found.append(f"a failed mint is not temporal_token_unavailable ({got})")
        # the boundary
        declared = {
            "name": "temporal",
            "scheme": "tcp",
            "host": "temporal",
            "port": 7233,
            "network": "10.231.0.0/23",
        }
        with _ProcessBoundary(_boundary(history=[declared])):
            outcome, call = _connect(env, resolve={"temporal": "10.231.1.7"})
        if (
            outcome != "connected"
            or call[0] != "10.231.1.7:7233"
            or call[1]["tls"].domain != "temporal"
        ):
            found.append(
                "a declared endpoint is not dialled at its pinned address with its name "
                f"({outcome}, {call})"
            )
        before = len(pb.refusal_events())
        with _ProcessBoundary(_boundary(registry=[{**declared, "scheme": "http"}])):
            got = _connect(env, resolve={"temporal": "10.231.1.7"})
        if got != ("refused", "temporal_not_permitted") or len(pb.refusal_events()) != before + 1:
            found.append(f"an address not declared on history is not refused and recorded ({got})")
        with _ProcessBoundary(_boundary(history=[declared])):
            got = _connect(env, resolve={"temporal": "192.0.2.9"})
        if got != ("refused", "temporal_not_permitted"):
            found.append(f"a name resolving outside the declared network is not refused ({got})")
        with _ProcessBoundary(_boundary(history=[declared])):
            got = _connect(env, resolve={})
        if got != ("refused", "temporal_unreachable"):
            found.append(f"an unresolved declared name is not an outage ({got})")
        with _ProcessBoundary(None):
            outcome, call = _connect(env)
        if (
            outcome != "connected"
            or call[0] != "temporal:7233"
            or call[1]["tls"].domain is not None
        ):
            found.append("with no boundary the configured address is not used unchanged")

        # a transport failure is temporal_unreachable
        async def broken(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("Failed client connect: tls handshake")

        with unittest.mock.patch.object(wfc.Client, "connect", broken):
            try:
                asyncio.run(wfc.connect(env))
                got2: object = "connected"
            except wfc.TemporalClientError as exc:
                got2 = exc.code
        if got2 != "temporal_unreachable":
            found.append(f"a connection failure is not temporal_unreachable ({got2})")
    found += _unloaded_boundary_problems()
    if "KEY" in repr(wfc.TemporalSettings("a:1", "n", b"CERT", b"KEY-MATERIAL", b"CA", None)):
        found.append("the settings' repr prints key material")
    return found


def test_client() -> None:
    found = client_problems()
    check(
        "FTF-0801-P1-CLIENT",
        f"the client is fail-closed, mTLS, minted and boundary-pinned ({found})",
        found == [],
    )


# --- mint (packages/litellm_client.mint_identity_token) -----------------------------------------


def mint_problems() -> list[str]:
    from packages.litellm_client import secret_manager_integration as smi

    found: list[str] = []
    config = object()
    calls: list[tuple[Any, ...]] = []

    def answering(payload: Any) -> Callable[..., Any]:
        def fake(cfg: Any, method: str, path: str, **_k: Any) -> Any:
            calls.append((cfg, method, path))
            return payload

        return fake

    with unittest.mock.patch.object(smi, "_request", answering({"data": {"token": "jwt-1"}})):
        got = smi.mint_identity_token("temporal-sovra-write", config=config)  # type: ignore[arg-type]
        longest = smi.mint_identity_token("a" * 63, config=config)  # type: ignore[arg-type]
    if got != "jwt-1" or longest != "jwt-1":
        found.append(f"a minted token is not returned ({got!r}, {longest!r})")
    if calls[:1] != [(config, "GET", "/v1/identity/oidc/token/temporal-sovra-write")]:
        found.append(f"the token is not read from identity/oidc/token/<role> ({calls[:1]})")
    for role in ("", "Temporal", "a/b", "../x", "a\n", "-a", "1a", "a" * 64, 5, None):
        calls.clear()
        with unittest.mock.patch.object(smi, "_request", answering({"data": {"token": "t"}})):
            try:
                smi.mint_identity_token(role, config=config)  # type: ignore[arg-type]
                outcome = "minted"
            except smi.SecretRefFormatError:
                outcome = "refused"
        if outcome != "refused" or calls:
            found.append(f"role {role!r}: {outcome}, {len(calls)} request(s)")
    answers: tuple[dict[str, Any], ...] = (
        {},
        {"data": None},
        {"data": "t"},
        {"data": {}},
        {"data": {"token": ""}},
        {"data": {"token": 5}},
    )
    for answer in answers:
        with unittest.mock.patch.object(smi, "_request", answering(answer)):
            try:
                smi.mint_identity_token("temporal-sovra-write", config=config)  # type: ignore[arg-type]
                outcome = "minted"
            except smi.SecretBackendError:
                outcome = "refused"
        if outcome != "refused":
            found.append(f"answer {answer!r} gave a token")
    return found


def test_mint() -> None:
    found = mint_problems()
    check(
        "FTF-0801-P1-MINT",
        f"a token is minted only for a lower-case role and only from a real answer ({found})",
        found == [],
    )


# --- cli -------------------------------------------------------------------------------------


def cli_problems() -> list[str]:
    found: list[str] = []

    class Service:
        def __init__(self, error: Exception | None) -> None:
            self.error = error
            self.asked: list[str] = []

        async def describe_namespace(self, request: Any) -> None:
            self.asked.append(request.namespace)
            if self.error is not None:
                raise self.error

    class FakeClient:
        namespace = "sovra"

        def __init__(self, error: Exception | None = None) -> None:
            self.workflow_service = Service(error)

    from temporalio.service import RPCError, RPCStatusCode

    def run(connect: Any, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(cli, "connect", connect),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    ok_client = FakeClient()

    async def ok(*_a: Any) -> FakeClient:
        return ok_client

    if run(ok, ["check-temporal"])[:2] != (
        0,
        "temporal_ok namespace=sovra\n",
    ) or ok_client.workflow_service.asked != ["sovra"]:
        found.append("a described namespace is not temporal_ok")

    async def refused(*_a: Any) -> None:
        raise wfc.TemporalClientError("temporal_tls_unavailable")

    if run(refused, ["check-temporal"])[:2] != (
        2,
        "temporal_refused code=temporal_tls_unavailable\n",
    ):
        found.append("a client refusal is not printed as its code with exit 2")
    for status, code in (
        (RPCStatusCode.NOT_FOUND, "temporal_namespace_missing"),
        (RPCStatusCode.PERMISSION_DENIED, "temporal_rpc_refused"),
    ):
        c = FakeClient(RPCError(f"secret {CANARY}", status, b""))

        async def rpc(*_a: Any, _c: FakeClient = c) -> FakeClient:
            return _c

        got = run(rpc, ["check-temporal"])
        if got[:2] != (2, f"temporal_refused code={code}\n") or CANARY in got[1] + got[2]:
            found.append(f"{status.name} is not {code}, content-free ({got})")

    async def odd(*_a: Any) -> None:
        raise TypeError(f"unexpected {CANARY}")

    got = run(odd, ["check-temporal"])
    if got[:2] != (2, "temporal_refused code=temporal_check_failed\n") or CANARY in got[1] + got[2]:
        found.append(f"an unexpected error is not a coded refusal ({got})")
    if run(ok, ["other"])[0] != 64:
        found.append("an unknown command is not a usage error")
    return found


def test_cli() -> None:
    found = cli_problems()
    check("FTF-0801-P1-CLI", f"check-temporal prints one coded line ({found})", found == [])


# --- issued set (condition 2) ----------------------------------------------------------------


def _volume_mounts(svc: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for v in svc.get("volumes") or []:
        if isinstance(v, str):
            parts = v.split(":")
            out.append((parts[0], parts[1] if len(parts) > 1 else ""))
        elif isinstance(v, dict):
            out.append((str(v.get("source")), str(v.get("target"))))
    return out


def issued_problems(compose_text: str, tls: str, namespace: str) -> list[str]:
    found: list[str] = []
    compose = yaml.safe_load(compose_text)
    services: dict[str, Any] = compose["services"]
    # the script issues exactly the named set
    dirs = dict(re.findall(r"^([A-Z])=(/tls/[a-z]+)$", tls, re.M))
    calls = re.findall(r"^client \"\$([A-Z])\" (\S+) (\S+)$", tls, re.M)
    issued = {(dirs.get(var, "?"), cn, owner) for var, cn, owner in calls}
    if len(calls) != 3 or issued != {(d, cn, owner) for _v, d, cn, owner in ISSUED}:
        found.append(f"temporal-tls issues {sorted(issued)}")
    if tls.count("openssl x509 -req") != 2 or tls.count("-subj") != 3:
        found.append(
            "temporal-tls signs something besides the server and the client() certificates"
        )
    if 'chmod 600 "$1/client.key"' not in tls or 'chown -R "$3" "$1"' not in tls:
        found.append("a client key is not 0600 and owned by its caller")
    if "rm -f /tmp/ca.key" not in tls:
        found.append("the CA key is not deleted")
    tls_svc = services.get("temporal-tls") or {}
    if {
        (v, t)
        for v, t in _volume_mounts(tls_svc)
        if v.startswith("temporal_tls_") and v != "temporal_tls_server"
    } != {(v, d) for v, d, _cn, _o in ISSUED}:
        found.append("temporal-tls does not write exactly the issued volumes")
    # who mounts each client volume, and as whom
    owner = {v: o for v, _d, _cn, o in ISSUED}
    for name, svc in services.items():
        if name == "temporal-tls":
            continue
        for vol, target in _volume_mounts(svc):
            if vol in CALLERS:
                if CALLERS[vol].get(name) != target:
                    found.append(f"{name} mounts {vol} at {target}")
                elif str(svc.get("user")) != owner[vol]:
                    found.append(f"{name} does not run as the owner of {vol} ({svc.get('user')})")
            elif (
                "client.key" in target or "temporal-client" in target or "temporal-admin" in target
            ):
                found.append(f"{name} mounts client material from {vol}")
    for name, svc in services.items():
        if "volumes_from" in svc:
            found.append(f"{name} inherits another service's volumes (volumes_from)")
        if name not in SERVER_VOLUME_HOLDERS and any(
            v == "temporal_tls_server" for v, _t in _volume_mounts(svc)
        ):
            found.append(f"{name} mounts the server certificate, which is also a client")
    for vol, callers in CALLERS.items():
        for name, target in callers.items():
            if (vol, target) not in _volume_mounts(services.get(name) or {}):
                found.append(f"{name} does not mount {vol}")
    worker = (services.get("workflow-worker") or {}).get("environment") or {}
    if any(
        not str(worker.get(k, "")).startswith("/etc/sovra/temporal-client/")
        for k in (
            "SOVRA_TEMPORAL_TLS_CERT_FILE",
            "SOVRA_TEMPORAL_TLS_KEY_FILE",
            "SOVRA_TEMPORAL_TLS_CA_FILE",
        )
    ):
        found.append("the worker's TLS files are not its own mounted certificate")
    if (services.get("workflow-worker") or {}).get("secrets"):
        found.append("the worker holds a Docker secret")
    if (
        "/etc/sovra/temporal-admin/client.key" not in namespace
        or "--namespace sovra" not in namespace
    ):
        found.append("the namespace job does not use the admin certificate for the sovra namespace")
    return found


def test_issued() -> None:
    found = issued_problems(
        COMPOSE.read_text(encoding="utf-8"),
        TLS_SH.read_text(encoding="utf-8"),
        NAMESPACE_SH.read_text(encoding="utf-8"),
    )
    check(
        "FTF-0801-P1-ISSUED",
        f"exactly the named client certificates, each with its one caller ({found})",
        found == [],
    )


# --- disclosed (condition 4) -----------------------------------------------------------------


def disclosed_problems(runbook: str, proof: str) -> list[str]:
    flat = " ".join(runbook.split())
    found = [
        f"the runbook does not say: {needle}"
        for needle in (
            DISCLOSURE,
            DISCLOSURE_RULE,
            "Access is bounded only by who holds a certificate",
        )
        if needle not in flat
    ]
    if "any holder of a client certificate is a full client" not in " ".join(proof.split()):
        found.append("this proof does not state the difference")
    return found


def test_disclosed() -> None:
    found = disclosed_problems(RUNBOOK.read_text(encoding="utf-8"), __doc__ or "")
    check(
        "FTF-0801-P1-DISCLOSED",
        f"no per-namespace claims in compact, stated plainly ({found})",
        found == [],
    )


# --- live (condition 3) ----------------------------------------------------------------------

LIVE_NEEDLES = (
    ('"P08b"', "the worker check is a live check of its own"),
    ('"workflow-worker",\n        "check-temporal",', "the worker's own check-temporal runs"),
    ('== "temporal_ok namespace=sovra"', "it must answer temporal_ok for the sovra namespace"),
    ('"failed reaching server" in lines.get("nocert", "")', "no certificate is refused"),
    ('"failed reaching server" in lines.get("plain", "")', "plaintext is refused"),
    ('"UNKNOWN_CA" in out.upper()', "a certificate from another CA is refused"),
    ('user="10001:10001"', "the Factory certificate is read as its owner"),
)


def live_problems(placement: str) -> list[str]:
    return [
        f"the live test does not check: {what}"
        for needle, what in LIVE_NEEDLES
        if needle not in placement
    ]


def test_live() -> None:
    found = live_problems(PLACEMENT.read_text(encoding="utf-8"))
    check("FTF-0801-P1-LIVE", f"the live placement test checks every case ({found})", found == [])


# --- faults ----------------------------------------------------------------------------------


def _compose_with(change: Callable[[dict[str, Any]], None]) -> str:
    doc = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    change(doc)
    return yaml.safe_dump(doc)


def _issued_with(
    compose_text: str | None = None, tls: str | None = None, namespace: str | None = None
) -> list[str]:
    return issued_problems(
        compose_text if compose_text is not None else COMPOSE.read_text(encoding="utf-8"),
        tls if tls is not None else TLS_SH.read_text(encoding="utf-8"),
        namespace if namespace is not None else NAMESPACE_SH.read_text(encoding="utf-8"),
    )


def _plain_converter() -> DataConverter:
    class Leaky(CompositePayloadConverter):
        def __init__(self) -> None:
            super().__init__(
                cf.ContentFreePayloadConverter(),
                *DefaultPayloadConverter.default_encoding_payload_converters,
            )

    return DataConverter(
        payload_converter_class=Leaky, failure_converter_class=cf.ContentFreeFailureConverter
    )


def _traced_converter() -> DataConverter:
    class Traced(cf.ContentFreeFailureConverter):
        def to_failure(
            self, exception: BaseException, payload_converter: Any, failure: Failure
        ) -> None:
            super().to_failure(exception, payload_converter, failure)
            failure.stack_trace = "Traceback ..."

    return DataConverter(
        payload_converter_class=cf.SovraPayloadConverter, failure_converter_class=Traced
    )


def _with_client_patch(target: str, value: Any) -> Callable[[], list[str]]:
    def run() -> list[str]:
        with unittest.mock.patch.object(wfc, target, value):
            return client_problems()

    return run


TLS_TEXT = TLS_SH.read_text(encoding="utf-8")

FAULTS: list[tuple[str, Callable[[], list[str]]]] = [
    (
        "a fourth client certificate issued",
        lambda: _issued_with(
            tls=TLS_TEXT.replace(
                'client "$A" sovra-temporal-admin 1000:1000',
                'client "$A" sovra-temporal-admin 1000:1000\nclient "$A" sovra-extra 1000:1000',
            )
        ),
    ),
    (
        "the workflow and Factory callers sharing one CN",
        lambda: _issued_with(
            tls=TLS_TEXT.replace('client "$W" sovra-workflow', 'client "$W" sovra-factory')
        ),
    ),
    ("the CA key kept", lambda: _issued_with(tls=TLS_TEXT.replace("rm -f /tmp/ca.key", "rm -f"))),
    (
        "a client key left world-readable",
        lambda: _issued_with(
            tls=TLS_TEXT.replace('chmod 600 "$1/client.key"', 'chmod 644 "$1/client.key"')
        ),
    ),
    (
        "an extra service mounting the worker's certificate",
        lambda: _issued_with(
            _compose_with(
                lambda c: c["services"]["training-worker"]["volumes"].append(
                    "temporal_tls_workflow:/etc/sovra/temporal-client:ro"
                )
            )
        ),
    ),
    (
        "the API mounting the admin certificate",
        lambda: _issued_with(
            _compose_with(
                lambda c: c["services"]["factory-api"]["volumes"].append("temporal_tls_admin:/x:ro")
            )
        ),
    ),
    (
        "a service mounting the Factory certificate",
        lambda: _issued_with(
            _compose_with(
                lambda c: c["services"]["orphan-sweeper"]["volumes"].append(
                    "temporal_tls_factory:/etc/sovra/temporal-client:ro"
                )
            )
        ),
    ),
    (
        "a service mounting the server certificate (also a client)",
        lambda: _issued_with(
            _compose_with(
                lambda c: c["services"]["training-worker"]["volumes"].append(
                    "temporal_tls_server:/etc/sovra/temporal-tls:ro"
                )
            )
        ),
    ),
    (
        "the API inheriting the worker's volumes",
        lambda: _issued_with(
            _compose_with(
                lambda c: c["services"]["factory-api"].update(volumes_from=["workflow-worker"])
            )
        ),
    ),
    (
        "the worker running as another uid",
        lambda: _issued_with(
            _compose_with(lambda c: c["services"]["workflow-worker"].update(user="0:0"))
        ),
    ),
    (
        "the namespace job running as the image's default",
        lambda: _issued_with(
            _compose_with(lambda c: c["services"]["temporal-namespace"].pop("user"))
        ),
    ),
    (
        "the worker given a Docker secret",
        lambda: _issued_with(
            _compose_with(
                lambda c: c["services"]["workflow-worker"].update(secrets=["sovra_db_sovra_app"])
            )
        ),
    ),
    ("a JSON fallback in the payload converter", lambda: converter_problems(_plain_converter)),
    ("a stack trace kept on a failure", lambda: converter_problems(_traced_converter)),
    ("the boundary skipped", _with_client_patch("_pinned_target", lambda s: (s.address, None))),
    (
        "TLS without the client certificate",
        _with_client_patch(
            "TLSConfig",
            lambda **k: _REAL_TLS(  # the real class, captured before the patch
                server_root_ca_cert=k["server_root_ca_cert"], domain=k["domain"]
            ),
        ),
    ),
    ("a failed mint connecting without a token", _with_client_patch("_token", lambda *_a: None)),
    (
        "the runbook silent on the missing claims",
        lambda: disclosed_problems(
            RUNBOOK.read_text(encoding="utf-8").replace(DISCLOSURE, ""), __doc__ or ""
        ),
    ),
    (
        "the SDK pinned by a range",
        lambda: sdk_problems(
            WF_PYPROJECT.read_text(encoding="utf-8").replace(SDK_PIN, "temporalio>=1.37"),
            ROOT_PYPROJECT.read_text(encoding="utf-8"),
            LOCK.read_text(encoding="utf-8"),
            DOCKERFILE.read_text(encoding="utf-8"),
        ),
    ),
    (
        "the live test without the rogue-CA case",
        lambda: live_problems(
            PLACEMENT.read_text(encoding="utf-8").replace('"UNKNOWN_CA" in out.upper()', "True")
        ),
    ),
]


def test_faults() -> None:
    for label, run in FAULTS:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                found = run()
            except Exception as exc:
                found = [f"crashed: {type(exc).__name__}: {exc}"]
        check("FTF-0801-P1-FAULT", f"fault -> RED: {label} ({found[:1]})", found != [])


def main() -> int:
    test_sdk()
    test_converter()
    test_client()
    test_mint()
    test_cli()
    test_issued()
    test_disclosed()
    test_live()
    test_faults()
    if FAILURES:
        print(f"FTF-0801-P1: {len(FAILURES)} failure(s)")
        return 1
    print(f"FTF-0801-P1: all checks passed ({len(FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
