"""FTF-H027-P3c-1a -- the `browser` surface of the private boundary: browser-surface ingress.

Meaning (Control-plane ruling, 2026-12-03 14:22Z): the boundary's `browser` surface lists the
origins a browser may call the API from -- exactly what `SOVRA_OIDC_ALLOWED_ORIGIN` admits (the
one origin the API grants CORS to and accepts at login and on state-changing requests). Each entry
is an origin: its scheme (`http` or `https`), host and port, and the private network that host
resolves in. It is not an outbound destination: nothing is ever dialled on `browser`.

Under an enforced boundary the API refuses to start unless its configured allowed origin is a
declared `browser` endpoint, matched exactly on scheme, host and port (no wildcard). An origin is
written the way a browser sends it, so a default port may be left out (`https://ui.corp.internal`
is port 443, `http://...` port 80); a port that is written is used as written. No boundary checks
nothing (unchanged); a manifest that does not load already stops the API at start.

Pure: no DNS lookup, no socket.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "BROWSER_SURFACE",
    "BrowserOriginNotPermittedError",
    "origin_endpoint_url",
    "require_browser_origin_in_boundary",
]

BROWSER_SURFACE = "browser"
_DEFAULT_PORTS = {"http": 80, "https": 443}


class BrowserOriginNotPermittedError(RuntimeError):
    """The API's allowed browser origin is not a declared `browser` origin of the enforced
    private boundary. Raised at start, so an operator learns it at boot rather than from every
    browser request being refused. Content-free: it names no host."""

    code = "browser_origin_not_permitted_by_private_boundary"

    def __init__(self) -> None:
        super().__init__("the browser origin is not permitted by the private boundary")


def origin_endpoint_url(origin: object) -> str | None:
    """The origin as the boundary's exact `scheme://host:port/` form, or None when it is not a
    bare origin (a path, query, fragment or userinfo, an unknown scheme, or no host)."""
    if type(origin) is not str or not origin or len(origin) > 2048:
        return None
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        return None
    default = _DEFAULT_PORTS.get(parsed.scheme)
    if default is None or parsed.hostname is None:
        return None
    if parsed.path or parsed.query or parsed.fragment or "@" in parsed.netloc:
        return None
    # The host exactly as written (a mixed-case spelling is a different, undeclared origin).
    netloc = parsed.netloc
    host = netloc[: netloc.rindex(":")] if port is not None else netloc
    return f"{parsed.scheme}://{host}:{default if port is None else port}/"


def require_browser_origin_in_boundary(origin: str | None, boundary: Any) -> None:
    """Raise `BrowserOriginNotPermittedError` when a private boundary is enforced and `origin`
    (the API's `SOVRA_OIDC_ALLOWED_ORIGIN`) is not a declared `browser` origin."""
    if boundary is None:
        return
    from packages.security.privacy_boundary import classify_destination

    url = origin_endpoint_url(origin)
    if url is None or classify_destination(boundary, BROWSER_SURFACE, url).endpoint is None:
        raise BrowserOriginNotPermittedError()
