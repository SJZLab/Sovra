"""FTF-H027-P4c -- every LiteLLM gateway call through the declared private boundary.

Control-plane ruling (2026-12-02): the LiteLLM gateway is its own boundary surface,
`gateway`, policed under FTF-0901 `model` and kept apart from the LLM judge's `judge`
surface. Every `packages.litellm_client` call site -- connection validation, catalog
discovery, model-info enrichment, registration-capability detection, the chat, streaming,
tool, structured-output and constrained-decoding probes, and route attestation -- goes
through `gateway_fetch` / `gateway_stream_fetch` here:

  * no private boundary configured: FTF-H006 `guarded_fetch` / `guarded_stream_fetch`
    itself, unchanged;
  * a boundary configured: the gateway must be named on its `gateway` surface by exact
    scheme, host and port (the committed manifest declares none, so every call is refused
    before a socket opens), the caller's H006 policy still shapes the URL and must admit
    the pinned address, and a refusal is H006's `OutboundPolicyError` -- each caller's
    existing `DESTINATION_DENIED` outcome, never an outage, never retried. A stream cut off
    with declared bytes still owed is a failed fetch, never a complete answer.

The boundary module is imported only when it may apply (already loaded, or
`SOVRA_PRIVATE_BOUNDARY` present); once it may, the process's cached
`runtime_private_boundary()` decides alone, as for every other routed transport.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from packages.security.outbound_guard import (
    BodyBudget,
    GuardedResponse,
    guarded_fetch,
    guarded_stream_fetch,
)
from packages.security.url_policy import ConnectionPolicy

__all__ = [
    "GATEWAY_SURFACE",
    "GatewayNotPermittedError",
    "gateway_fetch",
    "gateway_stream_fetch",
    "require_gateway_in_boundary",
]

GATEWAY_SURFACE = "gateway"
_BOUNDARY_ENV_VAR = "SOVRA_PRIVATE_BOUNDARY"
_BOUNDARY_MODULE = "packages.security.privacy_boundary"
# FTF-H012-P3-F1: a streamed completion may run long and pause between tokens, so it has no
# rate floor; its total is 600 s (no module setting exists to derive it from), and the idle
# bound -- no byte for the caller's own per-operation `timeout` -- is the socket timeout the
# guard keeps on every read. A buffered call keeps the guard's defaults: its server must
# answer within the caller's `timeout` already, so the 60 s header deadline cuts only a drip.
GATEWAY_STREAM_BODY = BodyBudget(total_s=600.0)


def _boundary_may_apply() -> bool:
    return _BOUNDARY_MODULE in sys.modules or _BOUNDARY_ENV_VAR in os.environ


def gateway_fetch(url: str, policy: ConnectionPolicy, **kwargs: Any) -> GuardedResponse:
    """One buffered gateway call: `guarded_fetch`'s signature and result."""
    if not _boundary_may_apply():
        return guarded_fetch(url, policy, **kwargs)
    from packages.security.privacy_boundary import guarded_fetch_in_boundary

    return guarded_fetch_in_boundary(url, policy, surface=GATEWAY_SURFACE, **kwargs)


def gateway_stream_fetch(url: str, policy: ConnectionPolicy, **kwargs: Any) -> Any:
    """One streamed gateway call: `guarded_stream_fetch`'s signature and stream interface
    (`status`, `headers`, `read_chunk`, `close`, context manager)."""
    kwargs.setdefault("body_budget", GATEWAY_STREAM_BODY)
    if not _boundary_may_apply():
        return guarded_stream_fetch(url, policy, **kwargs)
    from packages.security.privacy_boundary import guarded_stream_fetch_in_boundary

    return guarded_stream_fetch_in_boundary(url, policy, surface=GATEWAY_SURFACE, **kwargs)


class GatewayNotPermittedError(RuntimeError):
    """The configured LiteLLM gateway is not a declared `gateway` endpoint of the enforced
    private boundary (FTF-H027-P3b). Raised at start, so an operator learns it at boot rather
    than at the first model call. Content-free: it names no host."""

    code = "gateway_not_permitted_by_private_boundary"

    def __init__(self) -> None:
        super().__init__("the LiteLLM gateway host is not permitted by the private boundary")


def require_gateway_in_boundary(url: str | None, boundary: Any) -> None:
    """Raise `GatewayNotPermittedError` when a private boundary is enforced and the configured
    gateway `url` is not a declared `gateway` endpoint (exact scheme, host and port). No
    boundary, or no gateway configured, checks nothing. Pure: no DNS lookup, no socket."""
    if boundary is None or not url:
        return
    from packages.security.privacy_boundary import classify_destination

    if classify_destination(boundary, GATEWAY_SURFACE, f"{url.rstrip('/')}/").endpoint is None:
        raise GatewayNotPermittedError()
