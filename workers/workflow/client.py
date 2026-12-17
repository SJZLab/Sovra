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

The connection carries the content-free data converter (`content_free.data_converter`): no
payload reaches the history unless a declared schema admits it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretManagerError,
    mint_identity_token,
)
from temporalio.client import Client, TLSConfig

from workers.workflow.content_free import data_converter

__all__ = [
    "TemporalClientError",
    "TemporalSettings",
    "connect",
]

_ADDRESS = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?:[1-9][0-9]{0,4}$")
_NAMESPACE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")
_ROLE = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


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


async def connect(env: Mapping[str, str] | None = None) -> Client:
    """A connected client with mTLS, the token where one is configured, and the content-free
    converter. Every refusal is a `TemporalClientError` with a stable code."""
    source = os.environ if env is None else env
    settings = TemporalSettings.from_env(source)
    token = _token(settings, source)
    tls = TLSConfig(
        server_root_ca_cert=settings.ca,
        client_cert=settings.cert,
        client_private_key=settings.key,
    )
    try:
        return await Client.connect(
            settings.address,
            namespace=settings.namespace,
            tls=tls,
            api_key=token,
            data_converter=data_converter(),
        )
    except RuntimeError:
        raise TemporalClientError("temporal_unreachable") from None
