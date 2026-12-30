#!/usr/bin/env python3
"""FTF-1201 -- LiteLLM registration capability detection.

Runnable without any database and without any real external network
egress -- this suite builds and drives real local servers itself, matching
the no-DB/no-external-egress local-server pattern `tests/tasks/
test_ftf_0203.py` already established:

  - a real local HTTP server standing in for the OpenBao secret backend
    (the same KV v2 read shape `packages/litellm_client/
    secret_manager_integration.py` (FTF-0202, already CERTIFIED) actually
    calls);
  - real local HTTPS servers standing in for the organization's LiteLLM
    gateway, with a real self-signed CA this suite generates and installs
    into the sandbox's own system trust store for the duration of the run
    (removed again in `atexit`), so the "management_capable"/
    "inference_only" happy paths exercise real, unmodified TLS certificate
    validation.

This task's own acceptance clause ("Detect actual organization-approved
gateway management capability separately from inference key") and
negative_acceptance ("No assumption every virtual key can register
routes; lack of bootstrap permission is explicit blocker") are covered by
real, live socket round trips: a `proxy_admin` role reports
`management_capable`, every other real, documented LiteLLM proxy role
(including the read-only `proxy_admin_viewer`) reports `inference_only`,
and a denied/malformed/unreachable probe reports its own distinct
non-capable state -- never a silent `management_capable` default.

Run directly: python3 tests/tasks/test_ftf_1201.py
"""

# ruff: noqa: E501
from __future__ import annotations

import atexit
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from packages.litellm_client.litellm_registration_capability_detection import (  # noqa: E402
    REFUSED_BY_POLICY_DETAIL,
    RegistrationCapabilityResult,
    RegistrationCapabilityState,
    _extract_observed_role,
    _role_of_calling_user,
    default_capability_detection_policy,
    detect_registration_capability,
)
from packages.litellm_client.secret_manager_integration import OpenBaoConfig  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402

FAILURES: list[str] = []


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


# -- Real local secret-backend fixture (OpenBao KV v2 read subset) ----------

_SECRET_MOUNT = "secret"
_SECRET_PATH = "litellm/org1"
_SECRET_FIELD = "api_key"
_SECRET_VALUE = "sk-real-inference-key-1201"
_SECRET_TOKEN = "test-vault-token"


class _SecretBackendHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def _json(self, status: int, payload: dict[str, object] | None) -> None:
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        token = self.headers.get("X-Vault-Token")
        if token != _SECRET_TOKEN:
            self._json(403, {"errors": ["permission denied"]})
            return
        if self.path == f"/v1/{_SECRET_MOUNT}/data/{_SECRET_PATH}":
            self._json(
                200,
                {"data": {"data": {_SECRET_FIELD: _SECRET_VALUE}, "metadata": {"version": 1}}},
            )
        else:
            self._json(404, {"errors": []})


_SECRET_SERVER = ThreadingHTTPServer(("127.0.0.1", 0), _SecretBackendHandler)
_SECRET_PORT = _SECRET_SERVER.server_address[1]
threading.Thread(target=_SECRET_SERVER.serve_forever, daemon=True).start()
atexit.register(_SECRET_SERVER.shutdown)

_SECRET_CONFIG = OpenBaoConfig(address=f"http://127.0.0.1:{_SECRET_PORT}", token=_SECRET_TOKEN)


def _secret_ref(path: str = _SECRET_PATH) -> str:
    return f"openbao://{_SECRET_MOUNT}/{path}/{_SECRET_FIELD}"


# -- Real local TLS fixture: a genuine CA installed into the sandbox's own
#    system trust store -----------------------------------------------------

_TLS_TMP = Path(tempfile.mkdtemp(prefix="ftf-1201-tls-"))
_CA_TRUST_TARGET = Path("/usr/local/share/ca-certificates/ftf-1201-test-ca.crt")
_UPDATE_CA_AVAILABLE = (
    shutil.which("update-ca-certificates") is not None
    and shutil.which("openssl") is not None
    and shutil.which("sudo") is not None
    and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
)


def _run_openssl(args: list[str]) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def _generate_trusted_server_cert() -> tuple[Path, Path]:
    ca_key = _TLS_TMP / "ca.key"
    ca_crt = _TLS_TMP / "ca.crt"
    leaf_key = _TLS_TMP / "leaf.key"
    leaf_csr = _TLS_TMP / "leaf.csr"
    leaf_crt = _TLS_TMP / "leaf.crt"
    leaf_ext = _TLS_TMP / "leaf.ext"

    _run_openssl(["genrsa", "-out", str(ca_key), "2048"])
    _run_openssl(
        [
            "req",
            "-x509",
            "-new",
            "-key",
            str(ca_key),
            "-sha256",
            "-days",
            "2",
            "-out",
            str(ca_crt),
            "-subj",
            "/CN=FTF-1201 Test CA",
            # a CA Python 3.13's strict verification accepts (FTF-1201-F1b)
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
            "-addext",
            "subjectKeyIdentifier=hash",
        ]
    )
    _run_openssl(["genrsa", "-out", str(leaf_key), "2048"])
    _run_openssl(
        ["req", "-new", "-key", str(leaf_key), "-out", str(leaf_csr), "-subj", "/CN=127.0.0.1"]
    )
    leaf_ext.write_text(
        "subjectAltName=IP:127.0.0.1\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "authorityKeyIdentifier=keyid\n"
    )
    _run_openssl(
        [
            "x509",
            "-req",
            "-in",
            str(leaf_csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(leaf_crt),
            "-days",
            "2",
            "-sha256",
            "-extfile",
            str(leaf_ext),
        ]
    )
    subprocess.run(
        ["sudo", "cp", str(ca_crt), str(_CA_TRUST_TARGET)], check=True, capture_output=True
    )
    subprocess.run(["sudo", "update-ca-certificates"], check=True, capture_output=True)
    atexit.register(_remove_ca_trust)
    return leaf_crt, leaf_key


def _remove_ca_trust() -> None:
    subprocess.run(["sudo", "rm", "-f", str(_CA_TRUST_TARGET)], check=False, capture_output=True)
    subprocess.run(["sudo", "update-ca-certificates", "--fresh"], check=False, capture_output=True)


_TRUSTED_LEAF: Path | None = None
_TRUSTED_KEY: Path | None = None
if _UPDATE_CA_AVAILABLE:
    _TRUSTED_LEAF, _TRUSTED_KEY = _generate_trusted_server_cert()
else:
    print(
        "FTF-1201: this sandbox has no openssl/update-ca-certificates -- the "
        "live TLS-backed checks are skipped and disclosed here; the pure "
        "role-extraction unit checks still run and still count. GitHub "
        "Actions' ubuntu-latest runner has both tools."
    )


def _start_https_server(
    handler_cls: type[BaseHTTPRequestHandler], certfile: Path | None, keyfile: Path | None
) -> ThreadingHTTPServer:
    import ssl

    assert certfile is not None and keyfile is not None
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(certfile), keyfile=str(keyfile))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    atexit.register(server.shutdown)
    return server


def _policy_for(port: int) -> ConnectionPolicy:
    import ipaddress

    return ConnectionPolicy(
        name="test-litellm-gateway",
        allowed_schemes=frozenset({"https"}),
        allowed_ports=frozenset({port}),
        explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
    )


def _make_gateway_handler(
    *,
    valid_token: str,
    user_info_status: int = 200,
    user_info_body: bytes = b'{"user_role":"proxy_admin"}',
    key_info: tuple[int, bytes] = (200, b'{"key":"h","info":{"user_id":"u","allowed_routes":[]}}'),
) -> type[BaseHTTPRequestHandler]:
    class _GatewayHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def _respond(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization", "")
            if self.path == "/user/info":
                if auth != f"Bearer {valid_token}":
                    self._respond(401, b'{"error":"invalid token"}')
                    return
                self._respond(user_info_status, user_info_body)
            elif self.path == "/key/info" and auth == f"Bearer {valid_token}":
                # FTF-1201-F1b: the key's own record (its allowed_routes)
                self._respond(*key_info)
            else:
                self._respond(404, b"")

    return _GatewayHandler


# -- Tests --------------------------------------------------------------


def test_proxy_admin_role_is_management_capable() -> None:
    if not _UPDATE_CA_AVAILABLE:
        return
    handler = _make_gateway_handler(
        valid_token=_SECRET_VALUE, user_info_body=b'{"user_role":"proxy_admin"}'
    )
    server = _start_https_server(handler, _TRUSTED_LEAF, _TRUSTED_KEY)
    port = server.server_address[1]
    result = detect_registration_capability(
        base_url=f"https://127.0.0.1:{port}",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(port),
    )
    check(
        "FTF-1201",
        "a real proxy_admin role reports management_capable",
        result.state == RegistrationCapabilityState.MANAGEMENT_CAPABLE,
    )
    check("FTF-1201", "observed_role is recorded verbatim", result.observed_role == "proxy_admin")
    check(
        "FTF-1201",
        "checked_at is a real timezone-aware timestamp",
        result.checked_at.tzinfo is not None,
    )


def test_non_admin_roles_never_report_capable() -> None:
    if not _UPDATE_CA_AVAILABLE:
        return
    # proxy_admin_viewer is LiteLLM's own explicitly read-only admin role --
    # this is this task's own central negative_acceptance case: a role that
    # sounds admin-adjacent must never be treated as registration-capable.
    # A case or whitespace variant of proxy_admin is a different, unknown role: matched
    # exactly, never normalised into authority (FTF-H027-P4c-A mutation gate).
    for role in (
        "proxy_admin_viewer",
        "internal_user",
        "internal_user_viewer",
        "team",
        "customer",
        "PROXY_ADMIN",
        " proxy_admin",
        "proxy_admin ",
    ):
        handler = _make_gateway_handler(
            valid_token=_SECRET_VALUE,
            user_info_body=json.dumps({"user_role": role}).encode("utf-8"),
        )
        server = _start_https_server(handler, _TRUSTED_LEAF, _TRUSTED_KEY)
        port = server.server_address[1]
        result = detect_registration_capability(
            base_url=f"https://127.0.0.1:{port}",
            secret_ref=_secret_ref(),
            secret_config=_SECRET_CONFIG,
            policy=_policy_for(port),
        )
        check(
            "FTF-1201",
            f"role {role!r} never reports management_capable",
            result.state == RegistrationCapabilityState.INFERENCE_ONLY,
        )
        check(
            "FTF-1201", f"role {role!r} is recorded as observed_role", result.observed_role == role
        )


def test_forbidden_probe_is_explicit_blocker() -> None:
    if not _UPDATE_CA_AVAILABLE:
        return
    handler = _make_gateway_handler(valid_token="a-completely-different-key")
    server = _start_https_server(handler, _TRUSTED_LEAF, _TRUSTED_KEY)
    port = server.server_address[1]
    result = detect_registration_capability(
        base_url=f"https://127.0.0.1:{port}",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(port),
    )
    check(
        "FTF-1201",
        "a real gateway 401 on the probe reports forbidden, never management_capable",
        result.state == RegistrationCapabilityState.FORBIDDEN,
    )
    check("FTF-1201", "forbidden never carries an observed_role", result.observed_role is None)


def test_malformed_response_never_invents_capability() -> None:
    if not _UPDATE_CA_AVAILABLE:
        return
    handler = _make_gateway_handler(valid_token=_SECRET_VALUE, user_info_body=b"not json at all")
    server = _start_https_server(handler, _TRUSTED_LEAF, _TRUSTED_KEY)
    port = server.server_address[1]
    result = detect_registration_capability(
        base_url=f"https://127.0.0.1:{port}",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(port),
    )
    check(
        "FTF-1201",
        "a malformed /user/info body reports malformed_response, never management_capable",
        result.state == RegistrationCapabilityState.MALFORMED_RESPONSE,
    )

    handler2 = _make_gateway_handler(valid_token=_SECRET_VALUE, user_info_body=b'{"spend": 12.5}')
    server2 = _start_https_server(handler2, _TRUSTED_LEAF, _TRUSTED_KEY)
    port2 = server2.server_address[1]
    result2 = detect_registration_capability(
        base_url=f"https://127.0.0.1:{port2}",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(port2),
    )
    check(
        "FTF-1201",
        "a response with no recognizable user_role field reports malformed_response, "
        "never management_capable",
        result2.state == RegistrationCapabilityState.MALFORMED_RESPONSE,
    )


def test_secret_backend_states_are_real_and_distinct() -> None:
    policy = _policy_for(1)

    not_found = detect_registration_capability(
        base_url="https://127.0.0.1:1",
        secret_ref=_secret_ref("litellm/does-not-exist"),
        secret_config=_SECRET_CONFIG,
        policy=policy,
    )
    check(
        "FTF-1201",
        "an unknown secret path reports secret_not_found, never attempts the gateway",
        not_found.state == RegistrationCapabilityState.SECRET_NOT_FOUND,
    )

    unsupported = detect_registration_capability(
        base_url="https://127.0.0.1:1",
        secret_ref="vault://team/litellm/key",
        secret_config=_SECRET_CONFIG,
        policy=policy,
    )
    check(
        "FTF-1201",
        "an older vault:// reference with no real backend reports "
        "secret_backend_unsupported, never crashes",
        unsupported.state == RegistrationCapabilityState.SECRET_BACKEND_UNSUPPORTED,
    )

    no_config = detect_registration_capability(
        base_url="https://127.0.0.1:1",
        secret_ref=_secret_ref(),
        secret_config=None,
        policy=policy,
    )
    check(
        "FTF-1201",
        "no secret backend configured in this environment reports secret_backend_error, "
        "never a fabricated capability",
        no_config.state == RegistrationCapabilityState.SECRET_BACKEND_ERROR,
    )


def test_unreachable_gateway_never_reports_capable() -> None:
    result = detect_registration_capability(
        base_url="https://127.0.0.1:1",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(1),
        timeout=1.0,
    )
    check(
        "FTF-1201",
        "a real closed/unreachable destination reports unavailable, never management_capable",
        result.state == RegistrationCapabilityState.UNAVAILABLE,
    )


def test_default_policy_is_https_only_no_redirects() -> None:
    policy = default_capability_detection_policy()
    check(
        "FTF-1201",
        "the default capability-detection policy allows only https",
        policy.allowed_schemes == frozenset({"https"}),
    )
    check(
        "FTF-1201",
        "the default capability-detection policy does not follow redirects",
        policy.allow_redirects is False,
    )


def test_extract_observed_role_accepts_documented_shapes_only() -> None:
    check(
        "FTF-1201",
        "a bare top-level user_role is extracted",
        _extract_observed_role({"user_role": "proxy_admin"}) == "proxy_admin",
    )
    check(
        "FTF-1201",
        "a user_role nested under user_info is extracted",
        _extract_observed_role({"user_info": {"user_role": "internal_user"}}) == "internal_user",
    )
    check(
        "FTF-1201",
        "a user_role nested under data is extracted",
        _extract_observed_role({"data": {"user_role": "team"}}) == "team",
    )
    check(
        "FTF-1201",
        "a non-dict payload extracts no role",
        _extract_observed_role([1, 2, 3]) is None,
    )
    check(
        "FTF-1201",
        "a dict with no recognizable role field extracts none",
        _extract_observed_role({"spend": 1}) is None,
    )
    check(
        "FTF-1201",
        "a non-string user_role value is never returned as a role",
        _extract_observed_role({"user_role": 123}) is None,
    )


# -- Fault injection (Law 1): a deliberate regression this suite must catch -

_MODULE_PATH = ROOT / "packages" / "litellm_client" / "litellm_registration_capability_detection.py"


def test_fault_injection_treating_viewer_as_capable_is_caught() -> None:
    """Mutates the real, on-disk module so `proxy_admin_viewer` is folded
    into the capable-roles set, proves the mutated module genuinely
    reports `management_capable` for a real viewer-role response against a
    real gateway, then restores the file byte-identical whether or not the
    probe succeeded -- never merely that the mutation was syntactically
    applied."""
    if not _UPDATE_CA_AVAILABLE:
        return
    handler = _make_gateway_handler(
        valid_token=_SECRET_VALUE, user_info_body=b'{"user_role":"proxy_admin_viewer"}'
    )
    server = _start_https_server(handler, _TRUSTED_LEAF, _TRUSTED_KEY)
    port = server.server_address[1]

    baseline = detect_registration_capability(
        base_url=f"https://127.0.0.1:{port}",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(port),
    )
    check(
        "FTF-1201",
        "baseline (unmutated): a real proxy_admin_viewer role never reports management_capable",
        baseline.state == RegistrationCapabilityState.INFERENCE_ONLY,
    )

    original = _MODULE_PATH.read_bytes()
    try:
        text = original.decode("utf-8")
        pattern = re.compile(r'_MANAGEMENT_CAPABLE_ROLES = frozenset\(\{"proxy_admin"\}\)')
        match = pattern.search(text)
        check(
            "FTF-1201",
            "the fault-injection target line is present in the tracked module",
            match is not None,
        )
        mutated = pattern.sub(
            '_MANAGEMENT_CAPABLE_ROLES = frozenset({"proxy_admin", "proxy_admin_viewer"})', text
        )
        check("FTF-1201", "the mutation actually changed the file", mutated != text)
        _MODULE_PATH.write_text(mutated, encoding="utf-8")

        probe = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
from packages.litellm_client.litellm_registration_capability_detection import (
    detect_registration_capability, RegistrationCapabilityState,
)
from packages.litellm_client.secret_manager_integration import OpenBaoConfig
from packages.security.url_policy import ConnectionPolicy
import ipaddress

policy = ConnectionPolicy(
    name="p",
    allowed_schemes=frozenset({{"https"}}),
    allowed_ports=frozenset({{{port}}}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.0/8"),),
)
result = detect_registration_capability(
    base_url="https://127.0.0.1:{port}",
    secret_ref="openbao://secret/litellm/org1/api_key",
    secret_config=OpenBaoConfig(address="http://127.0.0.1:{_SECRET_PORT}", token={_SECRET_TOKEN!r}),
    policy=policy,
)
print("STATE=" + result.state.value)
"""
        result = subprocess.run(
            [sys.executable, "-c", probe], capture_output=True, text=True, timeout=30
        )
        check(
            "FTF-1201",
            "fault injection: widening the capable-roles set genuinely lets a real "
            f"proxy_admin_viewer response report management_capable "
            f"(stdout={result.stdout!r} stderr={result.stderr!r})",
            result.returncode == 0 and "STATE=management_capable" in result.stdout,
        )
    finally:
        _MODULE_PATH.write_bytes(original)
        restored = _MODULE_PATH.read_bytes()
        check(
            "FTF-1201",
            "the module file is restored byte-identical after fault injection",
            restored == original,
        )


# -- FTF-1201-F1: the shapes a real LiteLLM (1.81, the release the live proof pins) answers ----

# a self-lookup by an admin user's key, and by the master key: no user record in place
_REAL_SELF_LOOKUP_NO_USER = b'{"user_id":null,"user_info":null,"keys":[],"teams":[]}'


def _real_gateway(
    *,
    key_info: tuple[int, bytes] = (200, b'{"key":"h","info":{"user_id":"sovra-mgmt"}}'),
    user_record: tuple[int, bytes] = (
        200,
        b'{"user_id":"sovra-mgmt","user_info":{"user_id":"sovra-mgmt","user_role":"proxy_admin"}}',
    ),
    self_lookup: bytes = _REAL_SELF_LOOKUP_NO_USER,
    self_status: int = 200,
    user_path: str = "/user/info?user_id=sovra-mgmt",
    seen: list[str] | None = None,
) -> type[BaseHTTPRequestHandler]:
    class _Real(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

        def _respond(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if seen is not None:
                seen.append(self.path)
            if self.headers.get("Authorization", "") != f"Bearer {_SECRET_VALUE}":
                self._respond(401, b'{"error":"invalid token"}')
            elif self.path == "/user/info":
                self._respond(self_status, self_lookup)
            elif self.path == "/key/info":
                self._respond(*key_info)
            elif self.path == user_path:
                self._respond(*user_record)
            else:
                self._respond(404, b"")

    return _Real


def _detect_against(handler: type[BaseHTTPRequestHandler], suffix: str = "") -> object:
    server = _start_https_server(handler, _TRUSTED_LEAF, _TRUSTED_KEY)
    port = server.server_address[1]
    return detect_registration_capability(
        base_url=f"https://127.0.0.1:{port}{suffix}",
        secret_ref=_secret_ref(),
        secret_config=_SECRET_CONFIG,
        policy=_policy_for(port),
    )


def test_real_admin_key_is_read_through_its_user() -> None:
    if not _UPDATE_CA_AVAILABLE:
        return
    seen: list[str] = []
    result = _detect_against(_real_gateway(seen=seen))
    check(
        "FTF-1201-F1",
        f"a real admin user's key (self-lookup has no user record) is read through /key/info "
        f"and its own user's record, then its own route restriction: management_capable ({getattr(result, 'state', None)}, {seen})",
        getattr(result, "state", None) == RegistrationCapabilityState.MANAGEMENT_CAPABLE
        and getattr(result, "observed_role", None) == "proxy_admin"
        and seen == ["/user/info", "/key/info", "/user/info?user_id=sovra-mgmt", "/key/info"],
    )
    seen = []
    slashed = _detect_against(_real_gateway(seen=seen), suffix="/")
    check(
        "FTF-1201-F1",
        f"a base URL with a trailing slash reaches the same four lookups ({seen})",
        getattr(slashed, "state", None) == RegistrationCapabilityState.MANAGEMENT_CAPABLE
        and seen == ["/user/info", "/key/info", "/user/info?user_id=sovra-mgmt", "/key/info"],
    )
    from datetime import UTC, datetime

    refused = _role_of_calling_user(
        "https://127.0.0.1:9",
        _policy_for(10),
        headers={"Authorization": "Bearer x"},
        timeout=5.0,
        checked_at=datetime.now(UTC),
    )
    check(
        "FTF-1201-F1",
        "a follow-up lookup the policy refuses is the typed refusal, never a role",
        isinstance(refused, RegistrationCapabilityResult)
        and refused.state == RegistrationCapabilityState.UNAVAILABLE
        and refused.detail == REFUSED_BY_POLICY_DETAIL,
    )


def test_real_shapes_never_invent_capability() -> None:
    if not _UPDATE_CA_AVAILABLE:
        return
    malformed = RegistrationCapabilityState.MALFORMED_RESPONSE
    cases = (
        (
            "the master key: the gateway keeps no key record for it",
            {"key_info": (404, b"{}")},
            malformed,
        ),
        (
            "a key with no user",
            {"key_info": (200, b'{"key":"h","info":{"user_id":null}}')},
            malformed,
        ),
        ("a key record that is not JSON", {"key_info": (200, b"no")}, malformed),
        (
            "a key lookup the gateway refuses",
            {"key_info": (403, b"{}")},
            RegistrationCapabilityState.FORBIDDEN,
        ),
        (
            "a key lookup that fails",
            {"key_info": (500, b"{}")},
            RegistrationCapabilityState.UNAVAILABLE,
        ),
        (
            "the user is an internal user",
            {
                "user_record": (
                    200,
                    b'{"user_info":{"user_id":"sovra-mgmt","user_role":"internal_user"}}',
                )
            },
            RegistrationCapabilityState.INFERENCE_ONLY,
        ),
        (
            "the user is a read-only admin",
            {
                "user_record": (
                    200,
                    b'{"user_info":{"user_id":"sovra-mgmt","user_role":"proxy_admin_viewer"}}',
                )
            },
            RegistrationCapabilityState.INFERENCE_ONLY,
        ),
        (
            "the record returned is another user's",
            {
                "user_record": (
                    200,
                    b'{"user_info":{"user_id":"someone-else","user_role":"proxy_admin"}}',
                )
            },
            malformed,
        ),
        (
            "the user record has no role",
            {"user_record": (200, b'{"user_info":{"user_id":"sovra-mgmt"}}')},
            malformed,
        ),
        ("the user record is missing", {"user_record": (404, b"{}")}, malformed),
        (
            "a 404 that still carries the admin record",
            {
                "user_record": (
                    404,
                    b'{"user_info":{"user_id":"sovra-mgmt","user_role":"proxy_admin"}}',
                )
            },
            malformed,
        ),
        (
            "a self-lookup that fails is unavailable, even with the no-user shape",
            {"self_status": 500},
            RegistrationCapabilityState.UNAVAILABLE,
        ),
        (
            "a user id is compared exactly, case included",
            {
                "key_info": (200, b'{"key":"h","info":{"user_id":"Sovra-Mgmt"}}'),
                "user_path": "/user/info?user_id=Sovra-Mgmt",
                "user_record": (
                    200,
                    b'{"user_info":{"user_id":"Sovra-Mgmt","user_role":"proxy_admin"}}',
                ),
            },
            RegistrationCapabilityState.MANAGEMENT_CAPABLE,
        ),
        (
            "a numeric user id",
            {
                "key_info": (200, b'{"key":"h","info":{"user_id":7}}'),
                "user_path": "/user/info?user_id=7",
                "user_record": (200, b'{"user_info":{"user_id":7,"user_role":"proxy_admin"}}'),
            },
            malformed,
        ),
        (
            "a user id with query characters is sent encoded",
            {
                "key_info": (200, b'{"key":"h","info":{"user_id":"a&user_id=b#c"}}'),
                "user_path": "/user/info?user_id=a%26user_id%3Db%23c",
                "user_record": (
                    200,
                    b'{"user_info":{"user_id":"a&user_id=b#c","user_role":"proxy_admin"}}',
                ),
            },
            RegistrationCapabilityState.MANAGEMENT_CAPABLE,
        ),
        (
            "the looked-up role must be exactly proxy_admin",
            {
                "user_record": (
                    200,
                    b'{"user_info":{"user_id":"sovra-mgmt","user_role":" PROXY_ADMIN "}}',
                )
            },
            RegistrationCapabilityState.INFERENCE_ONLY,
        ),
        (
            "a self-lookup whose user_info is not null is not followed",
            {"self_lookup": b'{"user_id":null,"user_info":"x"}'},
            malformed,
        ),
        (
            "the user lookup is refused",
            {"user_record": (403, b"{}")},
            RegistrationCapabilityState.FORBIDDEN,
        ),
        (
            "the user lookup fails",
            {"user_record": (502, b"{}")},
            RegistrationCapabilityState.UNAVAILABLE,
        ),
        (
            "a self-lookup without the user_info key is not followed",
            {"self_lookup": b'{"spend": 12.5}'},
            malformed,
        ),
    )
    for label, shape, expected in cases:
        result = _detect_against(_real_gateway(**shape))
        check(
            "FTF-1201-F1",
            f"{label}: {expected.value} (got {getattr(result, 'state', None)})",
            getattr(result, "state", None) == expected,
        )


def test_network_calls_go_through_the_gateway_surface() -> None:
    import ast

    source = (
        ROOT / "packages" / "litellm_client" / "litellm_registration_capability_detection.py"
    ).read_text(encoding="utf-8")
    calls = {
        node.func.id
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    check(
        "FTF-1201",
        "FTF-H027-P4c requalification: every network call this module makes goes through "
        "the gateway boundary surface (gateway_transport), never the FTF-H006 guard directly",
        bool(calls & {"gateway_fetch", "gateway_stream_fetch"})
        and not calls & {"guarded_fetch", "guarded_stream_fetch"},
    )


def test_key_route_restrictions() -> None:
    """FTF-1201-F1b: a proxy_admin user's key is capable only when its own allowed_routes reach
    both /model/new and /model/delete (the proxy refuses any other route before any role)."""
    if not _UPDATE_CA_AVAILABLE:
        return
    capable = RegistrationCapabilityState.MANAGEMENT_CAPABLE
    inference = RegistrationCapabilityState.INFERENCE_ONLY
    malformed = RegistrationCapabilityState.MALFORMED_RESPONSE
    cases: tuple[tuple[str, object, RegistrationCapabilityState], ...] = (
        ("a key limited to info_routes", ["info_routes"], inference),
        (
            "a key limited to an explicit route list",
            ["/chat/completions", "/user/info", "/key/info"],
            inference,
        ),
        ("a key limited to llm_api_routes", ["llm_api_routes"], inference),
        ("a key limited to key_management_routes", ["key_management_routes"], inference),
        ("a key allowed only /model/new", ["/model/new"], inference),
        ("a key allowed a non-boundary prefix", ["/model/ne"], inference),
        ("a group name in another case", ["Management_Routes"], inference),
        ("a key whose route entries are not strings", [5, None, "/model/new"], inference),
        ("a key whose routes carry spaces", [" /model/new", "/model/delete "], inference),
        ("a key whose routes are upper-case", ["/MODEL/NEW", "/MODEL/DELETE"], inference),
        ("a key allowed management_routes", ["management_routes"], capable),
        ("a key allowed self_managed_routes", ["self_managed_routes"], capable),
        ("a key allowed org_admin_allowed_routes", ["org_admin_allowed_routes"], capable),
        ("a key allowed both registration routes", ["/model/new", "/model/delete"], capable),
        ("a key allowed the /model prefix", ["/model"], capable),
        ("a key allowed /model/*", ["/model/*"], capable),
        ("a key allowed /mod*", ["/mod*"], capable),
        ("a key allowed /model/new* only", ["/model/new*"], inference),
        ("a key with an empty allowed_routes", [], capable),
        ("a key with no allowed_routes", None, capable),
        ("a key whose allowed_routes is a string", "management_routes", malformed),
        ("a key whose allowed_routes is an object", {"routes": ["/model/new"]}, malformed),
    )
    for label, allowed, expected in cases:
        info = {"user_id": "sovra-mgmt", **({} if allowed is None else {"allowed_routes": allowed})}
        body = json.dumps({"key": "h", "info": info}).encode()
        for path, result in (
            ("real self-lookup", _detect_against(_real_gateway(key_info=(200, body)))),
            (
                "role in the self-lookup",
                _detect_against(
                    _make_gateway_handler(valid_token=_SECRET_VALUE, key_info=(200, body))
                ),
            ),
        ):
            check(
                "FTF-1201-F1b",
                f"{label} ({path}): {expected.value} (got {getattr(result, 'state', None)})",
                getattr(result, "state", None) == expected
                and (
                    expected != inference or getattr(result, "observed_role", None) == "proxy_admin"
                ),
            )
    for label, key_info, expected in (
        ("a key lookup the gateway refuses", (403, b"{}"), RegistrationCapabilityState.FORBIDDEN),
        ("a key lookup that fails", (500, b"{}"), RegistrationCapabilityState.UNAVAILABLE),
        ("no key record", (404, b"{}"), RegistrationCapabilityState.UNAVAILABLE),
        ("a key record without info", (200, b'{"key":"h"}'), malformed),
        ("a key record that is not JSON", (200, b"<html>"), malformed),
    ):
        result = _detect_against(
            _make_gateway_handler(valid_token=_SECRET_VALUE, key_info=key_info)
        )
        check(
            "FTF-1201-F1b",
            f"{label} behind an admin role: {expected.value}, never capable (got {getattr(result, 'state', None)})",
            getattr(result, "state", None) == expected,
        )


def test_restriction_lookup_fails_closed() -> None:
    """FTF-1201-F1b: when the role lookups succeed but the key's own restriction cannot be read
    (the connection drops, or the policy refuses the destination on that request), the answer is
    the typed failure, never capable."""
    if not _UPDATE_CA_AVAILABLE:
        return
    import socket as _socket

    from packages.litellm_client.litellm_registration_capability_detection import (
        _key_reaches_registration,
    )

    served = [0]

    class _DropSecondKeyLookup(_real_gateway()):  # type: ignore[misc]
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/key/info":
                served[0] += 1
                if served[0] == 2:
                    # the restriction lookup: the gateway drops the connection, no answer
                    self.connection.shutdown(_socket.SHUT_RDWR)
                    self.close_connection = True
                    return
            super().do_GET()

    class _DropSelfLookup(_real_gateway()):  # type: ignore[misc]
        def do_GET(self) -> None:  # noqa: N802
            self.connection.shutdown(_socket.SHUT_RDWR)
            self.close_connection = True

    dropped = _detect_against(_DropSelfLookup)
    check(
        "FTF-1201-F1b",
        f"a gateway that drops the connection on the first lookup: unavailable, never an exception (got {getattr(dropped, 'state', None)})",
        getattr(dropped, "state", None) == RegistrationCapabilityState.UNAVAILABLE,
    )
    result = _detect_against(_DropSecondKeyLookup)
    check(
        "FTF-1201-F1b",
        f"a connection lost on the restriction lookup: unavailable, never capable (got {getattr(result, 'state', None)}, {served[0]} key lookups)",
        getattr(result, "state", None) == RegistrationCapabilityState.UNAVAILABLE
        and served[0] == 2,
    )
    from datetime import UTC, datetime

    refused = _key_reaches_registration(
        "https://127.0.0.1:9",
        _policy_for(10),
        headers={"Authorization": "Bearer x"},
        timeout=5.0,
        checked_at=datetime.now(UTC),
        observed_role="proxy_admin",
    )
    check(
        "FTF-1201-F1b",
        "a restriction lookup the policy refuses: the typed refusal edge, never capable",
        refused is not None
        and refused.state == RegistrationCapabilityState.UNAVAILABLE
        and refused.detail == REFUSED_BY_POLICY_DETAIL,
    )


def test_route_matching_is_the_proxys() -> None:
    """FTF-1201-F1b: one allowed_routes entry matched as LiteLLM's RouteChecks matches it --
    case- and space-sensitive, a prefix only at a `/`, a trailing `*` wildcard, a known group."""
    from packages.litellm_client.litellm_registration_capability_detection import _entry_reaches

    for entry, route, expected in (
        ("/model/new", "/model/new", True),
        ("/model", "/model/new", True),
        ("/model/ne", "/model/new", False),
        ("/model/*", "/model/new", True),
        ("management_routes", "/model/new", True),
        ("info_routes", "/model/new", False),
        ("/x", "/X", False),
        ("/x", "/x ", False),
        ("/x", "/X/y", False),
        ("", "/model/new", False),
        (None, "/model/new", False),
    ):
        check(
            "FTF-1201-F1b",
            f"entry {entry!r} reaches {route!r}: {expected}",
            _entry_reaches(entry, route) is expected,
        )


def test_expired_key_is_forbidden() -> None:
    """FTF-1201-F1b: LiteLLM answers an expired key with 400 `expired_key`: forbidden, not an
    outage; any other 400 stays unavailable."""
    if not _UPDATE_CA_AVAILABLE:
        return
    for label, body, expected in (
        (
            "an expired key",
            b'{"error":{"message":"Authentication Error - Expired Key","type":"expired_key","code":"400"}}',
            RegistrationCapabilityState.FORBIDDEN,
        ),
        (
            "another 400",
            b'{"error":{"type":"bad_request"}}',
            RegistrationCapabilityState.UNAVAILABLE,
        ),
        ("a 400 that is not JSON", b"bad", RegistrationCapabilityState.UNAVAILABLE),
        (
            "a 400 whose error is text",
            b'{"error":"expired_key"}',
            RegistrationCapabilityState.UNAVAILABLE,
        ),
    ):
        result = _detect_against(
            _make_gateway_handler(
                valid_token=_SECRET_VALUE, user_info_status=400, user_info_body=body
            )
        )
        check(
            "FTF-1201-F1b",
            f"{label}: {expected.value} (got {getattr(result, 'state', None)})",
            getattr(result, "state", None) == expected,
        )


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()

    if FAILURES:
        print(f"FTF-1201 registration capability detection: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)

    print("FTF-1201 registration capability detection: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
