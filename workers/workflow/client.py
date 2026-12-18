"""FTF-0801-P1 -- the Factory's one way to open a Temporal client.

Settings come from the environment, read once, and fail closed with a typed code:

* `SOVRA_TEMPORAL_ADDRESS` (host:port), `SOVRA_TEMPORAL_NAMESPACE` (a lower-case name).
* mTLS is required: `SOVRA_TEMPORAL_TLS_CERT_FILE`, `SOVRA_TEMPORAL_TLS_KEY_FILE` (this
  process's client certificate and key) and `SOVRA_TEMPORAL_TLS_CA_FILE` (the CA that issued
  the server's certificate). The Temporal server requires a client certificate in both
  placements; a missing, unreadable or empty file is a refusal, never a plaintext connection.
* `SOVRA_TEMPORAL_TOKEN_ROLE` (optional): where the server authorizes callers by token
  (the production chart, FTF-R008-P2b), the OpenBao identity role whose signed token this process
  presents. It is minted from OpenBao (`identity/oidc/token/<role>`, the reader's token in
  `SOVRA_OPENBAO_TOKEN`) for each connection; a sealed or unreachable OpenBao is the typed
  `temporal_token_unavailable`, never a connection without the token.

Where a private boundary applies (`SOVRA_PRIVATE_BOUNDARY`, FTF-H027-P3b), the address must be
the `tcp` endpoint declared on the boundary's `history` surface: it is admitted before any socket
(`admit_tcp_destination`) and only the one validated address is dialled, with the declared name
kept as the TLS server name. A refusal is `temporal_not_permitted`; a declared name that does not
resolve is `temporal_unreachable` (an outage, never a refusal).

The connection carries the content-free data converter (`content_free.data_converter`): no
payload reaches the history unless a declared schema admits it, and then only encrypted by the
payload codec (`codec.AesGcmPayloadCodec`, FTF-H027 C10):

* The codec keyring, from exactly one source, read once per process and kept in memory only:
  `SOVRA_TEMPORAL_CODEC_KEY_REF` (the chart: an `openbao://<mount>/<path>/<field>` reference,
  read with this process's OpenBao token, `SOVRA_OPENBAO_ADDR` / `SOVRA_OPENBAO_TOKEN`) or
  `SOVRA_TEMPORAL_CODEC_KEY_FILE` (the compact placement: a file only the Temporal callers
  mount). Neither, both, unreadable (sealed, denied, missing) or malformed is a typed refusal
  (`temporal_codec_key_unavailable`, `temporal_codec_key_source_ambiguous`,
  `temporal_codec_key_ref_invalid`, `temporal_codec_keyring_invalid`): there is no client
  without the codec.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretBackendNotPermittedError,
    SecretManagerError,
    SecretRefFormatError,
    mint_identity_token,
    parse_secret_ref,
)
from temporalio.client import Client, TLSConfig

from workers.workflow.codec import (
    AesGcmPayloadCodec,
    Keyring,
    TemporalCodecError,
    load_keyring_from_file,
    load_keyring_from_openbao,
)
from workers.workflow.content_free import data_converter

__all__ = [
    "HISTORY_SURFACE",
    "TemporalClientError",
    "TemporalSettings",
    "connect",
]

_ADDRESS = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?:[1-9][0-9]{0,4}$")
_NAMESPACE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_ROLE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
HISTORY_SURFACE = "history"
_BOUNDARY_ENV_VAR = "SOVRA_PRIVATE_BOUNDARY"


class TemporalClientError(Exception):
    """A typed refusal to open a Temporal client. The message is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TemporalSettings:
    address: str
    namespace: str
    cert: bytes
    key: bytes
    ca: bytes
    token_role: str | None

    def __repr__(self) -> str:  # never print key material
        return f"TemporalSettings({self.address}, {self.namespace}, token_role={self.token_role})"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> TemporalSettings:
        address = env.get("SOVRA_TEMPORAL_ADDRESS", "")
        port_ok = (
            _ADDRESS.fullmatch(address) is not None and int(address.rsplit(":", 1)[1]) <= 65535
        )
        if not port_ok:
            raise TemporalClientError("temporal_address_invalid")
        namespace = env.get("SOVRA_TEMPORAL_NAMESPACE", "")
        if _NAMESPACE.fullmatch(namespace) is None:
            raise TemporalClientError("temporal_namespace_invalid")
        files = []
        for name in (
            "SOVRA_TEMPORAL_TLS_CERT_FILE",
            "SOVRA_TEMPORAL_TLS_KEY_FILE",
            "SOVRA_TEMPORAL_TLS_CA_FILE",
        ):
            path = env.get(name, "")
            try:
                data = Path(path).read_bytes() if path else b""
            except OSError:
                data = b""
            if not data:
                raise TemporalClientError("temporal_tls_unavailable")
            files.append(data)
        role = env.get("SOVRA_TEMPORAL_TOKEN_ROLE") or None
        if role is not None and _ROLE.fullmatch(role) is None:
            raise TemporalClientError("temporal_token_role_invalid")
        return cls(address, namespace, files[0], files[1], files[2], role)


def _token(settings: TemporalSettings, env: Mapping[str, str]) -> str | None:
    if settings.token_role is None:
        return None
    try:
        config = OpenBaoConfig.from_env(env)
        return mint_identity_token(settings.token_role, config=config)
    except SecretManagerError:
        raise TemporalClientError("temporal_token_unavailable") from None


def _pinned_target(settings: TemporalSettings) -> tuple[str, str | None]:
    """(the address to dial, the TLS server name): the configured address unchanged with no
    boundary; with one, the validated address of the declared `history` endpoint and its name."""
    if (
        "packages.security.privacy_boundary" not in sys.modules
        and _BOUNDARY_ENV_VAR not in os.environ
    ):
        return settings.address, None
    from packages.security.privacy_boundary import (
        BOUNDARY_REFUSALS,
        BoundaryTransportError,
        admit_tcp_destination,
        runtime_private_boundary,
    )

    boundary = runtime_private_boundary()
    if boundary is None:
        return settings.address, None
    host, port = settings.address.rsplit(":", 1)
    try:
        pinned = admit_tcp_destination(boundary, HISTORY_SURFACE, host, int(port))
    except BoundaryTransportError:
        raise TemporalClientError("temporal_unreachable") from None
    except BOUNDARY_REFUSALS:
        raise TemporalClientError("temporal_not_permitted") from None
    literal = pinned if ":" not in pinned else f"[{pinned}]"
    return f"{literal}:{port}", host


_KEYRINGS: dict[str, Keyring] = {}


def _keyring(env: Mapping[str, str]) -> Keyring:
    """The codec keyring from its one source, read once per process (a failure is not cached)."""
    ref = env.get("SOVRA_TEMPORAL_CODEC_KEY_REF") or ""
    path = env.get("SOVRA_TEMPORAL_CODEC_KEY_FILE") or ""
    if ref and path:
        raise TemporalClientError("temporal_codec_key_source_ambiguous")
    if not ref and not path:
        raise TemporalClientError("temporal_codec_key_unavailable")
    if ref:
        try:
            parse_secret_ref(ref)
        except SecretRefFormatError:
            raise TemporalClientError("temporal_codec_key_ref_invalid") from None
    source = f"openbao:{ref}" if ref else f"file:{path}"
    held = _KEYRINGS.get(source)
    if held is not None:
        return held
    try:
        if ref:
            keyring = load_keyring_from_openbao(ref, OpenBaoConfig.from_env(env))
        else:
            keyring = load_keyring_from_file(path)
    except (SecretManagerError, SecretBackendNotPermittedError):
        raise TemporalClientError("temporal_codec_key_unavailable") from None
    except TemporalCodecError as exc:
        raise TemporalClientError(exc.code) from None
    _KEYRINGS[source] = keyring
    return keyring


async def connect(env: Mapping[str, str] | None = None) -> Client:
    """A connected client with mTLS, the token where one is configured, and the content-free
    converter followed by the encrypting codec. Every refusal is a `TemporalClientError` with a
    stable code."""
    source = os.environ if env is None else env
    settings = TemporalSettings.from_env(source)
    target, server_name = _pinned_target(settings)
    codec = AesGcmPayloadCodec(_keyring(source))
    token = _token(settings, source)
    tls = TLSConfig(
        server_root_ca_cert=settings.ca,
        domain=server_name,
        client_cert=settings.cert,
        client_private_key=settings.key,
    )
    try:
        return await Client.connect(
            target,
            namespace=settings.namespace,
            tls=tls,
            api_key=token,
            data_converter=data_converter(codec),
        )
    except RuntimeError:
        raise TemporalClientError("temporal_unreachable") from None
