"""FTF-0614-P3 -- resolve an evaluation's model route through the organization's LiteLLM gateway.

Control-plane P3 ruling (a): `--model-route <alias>` is resolved BEFORE the Inspect run's network
guard is armed, from the organization's own LiteLLM gateway connection (FTF-0201: base URL and a
secret reference, never a raw key) to exactly one host, one port and one validated address, plus
the route's credential. Nothing here sends a request.

* The connection must be the organization's own and `active`; its base URL must be `https`.
* The host is resolved once, here, and every address is validated by the H006 outbound policy
  (`resolve_and_validate`); the first validated address is pinned. During the run the guard
  admits a connection to exactly this address and port (a changed DNS answer later is refused at
  connect: it is a different address).
* The credential comes from the connection's secret reference through the configured secret
  manager (FTF-0202, OpenBao). No secret manager configured, the reference unresolvable, or the
  secret empty -> `GatewayRouteBlocked("gateway_key_not_configured")`: the run is BLOCKED_EXTERNAL
  and never answered by a stand-in or a simulated model.

Errors carry a stable code only; no host, URL or key reaches a message or a repr.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretManagerError,
    resolve_secret_ref,
)
from packages.security.outbound_guard import OutboundGuardError, resolve_and_validate
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError
from sqlalchemy.orm import Session

from app.db.tenant_context import TenantContext
from app.litellm.connection_crud import ConnectionNotFoundError, get_connection

__all__ = [
    "CODE_GATEWAY_KEY_NOT_CONFIGURED",
    "CODE_GATEWAY_NOT_FOUND",
    "CODE_GATEWAY_ROUTE_INVALID",
    "CODE_GATEWAY_UNRESOLVED",
    "GatewayRoute",
    "GatewayRouteBlocked",
    "openbao_credential_resolver",
    "resolve_gateway_route",
]

CODE_GATEWAY_KEY_NOT_CONFIGURED: Final = "gateway_key_not_configured"
CODE_GATEWAY_NOT_FOUND: Final = "gateway_connection_not_found"
CODE_GATEWAY_ROUTE_INVALID: Final = "gateway_route_invalid"
CODE_GATEWAY_UNRESOLVED: Final = "gateway_unresolved"
# A LiteLLM model alias: what the gateway routes, never a URL or a path.
_ALIAS: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_POLICY: Final = ConnectionPolicy(
    name="evaluation_model_route", allowed_schemes=frozenset({"https"})
)

CredentialResolver = Callable[[str], str | None]


class GatewayRouteBlocked(Exception):
    """The route cannot be used. The text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class GatewayRoute:
    """One resolved, pinned model route. `credential` never appears in a repr."""

    alias: str
    scheme: str
    host: str
    port: int
    address: str
    base_path: str
    connection_id: uuid.UUID
    credential: str = field(repr=False)

    def __repr__(self) -> str:
        return f"GatewayRoute(alias={self.alias!r}, connection_id={self.connection_id})"


def openbao_credential_resolver(env: Mapping[str, str]) -> CredentialResolver:
    """Resolves a secret reference through the configured OpenBao (FTF-0202). Unconfigured or
    unresolvable -> None (the caller reports `gateway_key_not_configured`)."""

    def resolve(secret_ref: str) -> str | None:
        try:
            config = OpenBaoConfig.from_env(env)
            return resolve_secret_ref(secret_ref, config=config)
        except (SecretManagerError, ValueError):
            return None

    return resolve


def resolve_gateway_route(
    session: Session,
    context: TenantContext,
    *,
    connection_id: uuid.UUID,
    alias: str,
    credential_resolver: CredentialResolver,
    resolver: Callable[[str, int, ConnectionPolicy], list[tuple[int, str]]] = resolve_and_validate,
) -> GatewayRoute:
    """The organization's model route `alias` on its LiteLLM connection, resolved and pinned, or
    `GatewayRouteBlocked`."""
    if type(alias) is not str or _ALIAS.fullmatch(alias) is None:
        raise GatewayRouteBlocked(CODE_GATEWAY_ROUTE_INVALID)
    try:
        connection = get_connection(session, context, connection_id)
    except ConnectionNotFoundError:
        raise GatewayRouteBlocked(CODE_GATEWAY_NOT_FOUND) from None
    if connection.status != "active":
        raise GatewayRouteBlocked(CODE_GATEWAY_NOT_FOUND)
    parts = urlsplit(connection.base_url)
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
        raise GatewayRouteBlocked(CODE_GATEWAY_ROUTE_INVALID)
    try:
        port = parts.port or 443
    except ValueError:
        raise GatewayRouteBlocked(CODE_GATEWAY_ROUTE_INVALID) from None
    try:
        addresses = resolver(parts.hostname, port, _POLICY)
    except (OutboundGuardError, OutboundPolicyError):
        raise GatewayRouteBlocked(CODE_GATEWAY_UNRESOLVED) from None
    if not addresses:
        raise GatewayRouteBlocked(CODE_GATEWAY_UNRESOLVED)
    credential = credential_resolver(connection.secret_ref)
    if type(credential) is not str or not credential.strip():
        raise GatewayRouteBlocked(CODE_GATEWAY_KEY_NOT_CONFIGURED)
    return GatewayRoute(
        alias=alias,
        scheme="https",
        host=parts.hostname,
        port=port,
        address=addresses[0][1],
        base_path=parts.path.rstrip("/"),
        connection_id=connection.id,
        credential=credential,
    )
