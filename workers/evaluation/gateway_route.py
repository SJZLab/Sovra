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

`chat_transport(route)` is the one transport a bridged run's hook uses to reach the route: one
`POST <base>/v1/chat/completions` through #1182's `gateway_fetch` (the private boundary's
`gateway` surface when one is configured, FTF-H006 `guarded_fetch` otherwise), with the route's
credential and the route's alias as the model. Both paths make exactly one lookup of the host
and one connection to one validated address -- the shape the run's guard admits (P3 ruling 2a).
A DNS answer that differs from the address pinned here is refused by the guard at connect:
the run fails closed (disclosed: a round-robin gateway can be refused).

Errors carry a stable code only; no host, URL or key reaches a message or a repr.

FTF-0614-P3-F1 (Control-plane ruling on BLOCKING 1: derive, do not compare-and-trust). The route
belongs to the run's pinned target, never to the caller: `target_model_route` reads it from the
target's own records, tenant-scoped, before any secret or DNS is touched --

* a baseline catalog entry: its `litellm_connection_id` and `public_model_name`;
* a model version: its `external_provider_model_ref` and the `litellm_connection_id` of the one
  import job whose result it is (only an external-endpoint import records a connection; zero
  such jobs, or more than one, is no route).

A target with no route recorded is refused (`target_route_not_recorded`), never defaulted; a
target that is not the organization's (or not in the run's project) is `target_not_found`.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

from packages.litellm_client.gateway_transport import gateway_fetch
from packages.litellm_client.secret_manager_integration import (
    OpenBaoConfig,
    SecretManagerError,
    resolve_secret_ref,
)
from packages.security.outbound_guard import OutboundGuardError, resolve_and_validate
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.tenant_isolation_query_guards import execute_tenant_scoped
from app.db.tenant_context import TenantContext
from app.litellm.connection_crud import ConnectionNotFoundError, get_connection
from app.litellm.model_catalog_mapping_store import ModelCatalogEntryRecord
from app.model_versions.model_import_schema import ModelImportJob
from app.model_versions.model_version_schema import ModelVersion
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import AdmittedRoute

__all__ = [
    "CODE_GATEWAY_KEY_NOT_CONFIGURED",
    "CODE_GATEWAY_NOT_FOUND",
    "CODE_GATEWAY_ROUTE_INVALID",
    "CODE_GATEWAY_UNRESOLVED",
    "CODE_TARGET_NOT_FOUND",
    "CODE_TARGET_ROUTE_NOT_RECORDED",
    "DEFAULT_ROUTE_POLICY",
    "GatewayCallError",
    "GatewayRoute",
    "chat_transport",
    "GatewayRouteBlocked",
    "openbao_credential_resolver",
    "resolve_gateway_route",
    "TargetRoute",
    "target_model_route",
]

CODE_GATEWAY_KEY_NOT_CONFIGURED: Final = "gateway_key_not_configured"
CODE_GATEWAY_NOT_FOUND: Final = "gateway_connection_not_found"
CODE_GATEWAY_ROUTE_INVALID: Final = "gateway_route_invalid"
CODE_GATEWAY_UNRESOLVED: Final = "gateway_unresolved"
CODE_TARGET_NOT_FOUND: Final = "target_not_found"
CODE_TARGET_ROUTE_NOT_RECORDED: Final = "target_route_not_recorded"
# A LiteLLM model alias: what the gateway routes, never a URL or a path.
_ALIAS: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
# https only, no private range, no redirects (FTF-0201's own default). An organization's
# internal gateway needs an explicit private allowlist (FTF-0902), not a wider default.
DEFAULT_ROUTE_POLICY: Final = ConnectionPolicy(
    name="evaluation_model_route", allowed_schemes=frozenset({"https"})
)
_CHAT_PATH: Final = "/v1/chat/completions"
_MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024

CredentialResolver = Callable[[str], str | None]


class GatewayCallError(Exception):
    """One model call through the route failed. The text is the stable code only."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_DEFAULT_PORTS = {"https": 443, "http": 80}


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
    policy: ConnectionPolicy = field(default=DEFAULT_ROUTE_POLICY, repr=False)

    def __repr__(self) -> str:
        return f"GatewayRoute(alias={self.alias!r}, connection_id={self.connection_id})"

    def admitted(self) -> AdmittedRoute:
        """What the run's guard admits: this host, this port, this pinned address."""
        return AdmittedRoute(host=self.host, port=self.port, address=self.address)

    @property
    def chat_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}{self.base_path}{_CHAT_PATH}"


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
    policy: ConnectionPolicy = DEFAULT_ROUTE_POLICY,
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
    # the scheme exactly as stored: a case or whitespace variant is refused, never normalized
    scheme = connection.base_url.partition("://")[0]
    if (
        scheme not in policy.allowed_schemes
        or not parts.hostname
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
    ):
        raise GatewayRouteBlocked(CODE_GATEWAY_ROUTE_INVALID)
    try:
        port = parts.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:
        raise GatewayRouteBlocked(CODE_GATEWAY_ROUTE_INVALID) from None
    if port is None:
        raise GatewayRouteBlocked(CODE_GATEWAY_ROUTE_INVALID)
    try:
        addresses = resolver(parts.hostname, port, policy)
    except (OutboundGuardError, OutboundPolicyError):
        raise GatewayRouteBlocked(CODE_GATEWAY_UNRESOLVED) from None
    if not addresses:
        raise GatewayRouteBlocked(CODE_GATEWAY_UNRESOLVED)
    credential = credential_resolver(connection.secret_ref)
    if type(credential) is not str or not credential or credential.isspace():
        raise GatewayRouteBlocked(CODE_GATEWAY_KEY_NOT_CONFIGURED)
    return GatewayRoute(
        alias=alias,
        scheme=scheme,
        host=parts.hostname,
        port=port,
        address=addresses[0][1],
        base_path=parts.path.rstrip("/"),
        connection_id=connection.id,
        credential=credential,
        policy=policy,
    )


@dataclass(frozen=True)
class TargetRoute:
    """The model route the run's target itself records: one gateway connection and one alias."""

    connection_id: uuid.UUID
    alias: str


def target_model_route(
    session: Session,
    context: TenantContext,
    *,
    project_id: uuid.UUID,
    model_version_id: uuid.UUID | None,
    baseline_catalog_entry_id: uuid.UUID | None,
) -> TargetRoute:
    """The route recorded by the run's one pinned target (see the module docstring), or
    `GatewayRouteBlocked`. Every read is scoped to the organization (and a model version also to
    the run's project), so another tenant's row is never seen."""
    org = context.organization_id
    if model_version_id is None:
        entry = (
            execute_tenant_scoped(
                session,
                org,
                select(ModelCatalogEntryRecord).where(
                    ModelCatalogEntryRecord.organization_id == org,
                    ModelCatalogEntryRecord.id == baseline_catalog_entry_id,
                ),
            )
            .scalars()
            .one_or_none()
        )
        if entry is None:
            raise GatewayRouteBlocked(CODE_TARGET_NOT_FOUND)
        return TargetRoute(entry.litellm_connection_id, entry.public_model_name)
    version = (
        execute_tenant_scoped(
            session,
            org,
            select(ModelVersion).where(
                ModelVersion.organization_id == org,
                ModelVersion.project_id == project_id,
                ModelVersion.id == model_version_id,
            ),
        )
        .scalars()
        .one_or_none()
    )
    if version is None:
        raise GatewayRouteBlocked(CODE_TARGET_NOT_FOUND)
    # the connection of the one import whose result this version is (a job names a result only
    # once it has succeeded: a database CHECK); none, or more than one, is no route
    connections = list(
        execute_tenant_scoped(
            session,
            org,
            select(ModelImportJob.litellm_connection_id).where(
                ModelImportJob.organization_id == org,
                ModelImportJob.project_id == project_id,
                ModelImportJob.result_model_version_id == version.id,
            ),
        ).scalars()
    )
    alias = version.external_provider_model_ref
    if alias is None or len(connections) != 1 or connections[0] is None:
        raise GatewayRouteBlocked(CODE_TARGET_ROUTE_NOT_RECORDED)
    return TargetRoute(connections[0], alias)


def chat_transport(
    route: GatewayRoute, *, timeout: float = 60.0
) -> Callable[[AdmittedRoute, dict[str, object]], object]:
    """The hook's transport for `route` (see the module docstring). The request's model is the
    route's alias, whatever the adapter asked for; the parsed JSON body is returned for the
    hook's P2 capture and filter. Every failure is a `GatewayCallError` code: never retried,
    never answered by anything else."""
    admitted = route.admitted()

    def send(target: AdmittedRoute, body: dict[str, object]) -> object:
        if target != admitted:
            raise GatewayCallError("gateway_route_mismatch")
        payload = json.dumps({**body, "model": route.alias}).encode("utf-8")
        try:
            response = gateway_fetch(
                route.chat_url,
                route.policy,
                method="POST",
                headers={
                    "Authorization": f"Bearer {route.credential}",
                    "Content-Type": "application/json",
                },
                body=payload,
                timeout=timeout,
                max_bytes=_MAX_RESPONSE_BYTES,
            )
        except OutboundPolicyError:
            raise GatewayCallError("gateway_destination_denied") from None
        except OutboundGuardError:
            raise GatewayCallError("gateway_connection_failed") from None
        if response.status in (401, 403):
            raise GatewayCallError("gateway_credential_rejected")
        if response.status != 200:
            raise GatewayCallError("gateway_call_failed")
        try:
            parsed = json.loads(response.body)
        except (ValueError, UnicodeDecodeError):
            raise GatewayCallError("gateway_response_invalid") from None
        if type(parsed) is not dict:
            raise GatewayCallError("gateway_response_invalid")
        return parsed

    return send
