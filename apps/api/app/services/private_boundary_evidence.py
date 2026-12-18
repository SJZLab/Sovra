"""Per-deployment private-boundary evidence (FTF-H027-P3c-2), for the FTF-0909 report.

Run inside the deployment, with the deployment's own boundary and resolver:

    python -m app.services.private_boundary_evidence --out DIR

It writes ONE probe-evidence file for `private_boundary_enforced` through
`write_probe_evidence`, bound to the loaded boundary's id and digest. Nothing here is asserted:
each check records what was observed, and the report computes the status.

* `manifest_bound` -- the process's boundary is the manifest `SOVRA_PRIVATE_BOUNDARY` names.
* `<surface>_refused` -- the collector listens on a loopback port the manifest does not declare
  and dials it through the boundary function every caller of that surface goes through (named
  in the check's kind). Passed only when the typed refusal is raised, the listener saw no
  connection, and a control dial made without the boundary did reach the same listener.
  `browser` is ingress: its check is an undeclared origin refused by the start check's own
  function.
* `<surface>_routed` -- every destination the manifest declares on the surface is dialled
  through the same function; observed is `<reached>/<declared>`, or `none_declared`.
  `browser` origins are never dialled: each must be admitted by the start check's function.
* `blocked_egress_counted` -- the boundary's blocked-egress counters (FTF-H027-F10): each
  egress surface's refused dial above added exactly one count, on that surface and under one
  refusal code, to the process's own counters (`privacy_boundary.refusal_counts`), and nothing
  else (another surface, `unknown`) was counted during that dial. The detail holds each
  surface's counted (code, count) and the process's counters at the end. `browser` is ingress
  (the start check counts nothing).
* `dns_forwarding_closed` -- the deployment's resolver is asked for one public name the
  manifest does not declare. An answer means the resolver carries queries outside (a path the
  boundary does not govern): the check fails.

The evidence is bound to the commit of the code that ran: git's, or in an image (which has no
git metadata) the commit the image recorded when it was built. A missing or malformed record is
a refusal; nothing is written on a guess.

Exit status: 0 when the evidence file was written (whatever it shows), 2 when no private
boundary is enforced (nothing is written), 1 when the boundary, the commit record or the output
cannot be used.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import socket
import ssl
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from packages.security import privacy_boundary as pb
from packages.security.browser_origin import (
    BrowserOriginNotPermittedError,
    require_browser_origin_in_boundary,
)
from packages.security.outbound_guard import OutboundPolicyError
from packages.security.url_policy import ConnectionPolicy
from packages.security.zero_egress_qualification_report import (
    BOUNDARY_ENTRY_FUNCTIONS,
    BOUNDARY_EVIDENCE_SURFACES,
    BOUNDARY_MANIFEST_RAW,
    BOUNDARY_PROBE,
    COUNTED,
    NONE_DECLARED,
    ZeroEgressReportError,
    write_probe_evidence,
)

__all__ = ["PUBLIC_NAME", "collect", "main"]

# One well-known public name (IANA-reserved for documentation, publicly resolvable).
PUBLIC_NAME = "example.com"
DIAL_TIMEOUT_S = 5.0
# What the start check and the boundary's TCP function raise for an undeclared destination.
_DIRECT_REFUSALS: tuple[type[BaseException], ...] = (
    BrowserOriginNotPermittedError,
    *pb.BOUNDARY_REFUSALS,
)
_LOOPBACK = "127.0.0.1"


def _policy() -> ConnectionPolicy:
    """The caller policy the collector hands the guarded entry points: every private range and
    port, so a refusal observed here is the boundary's and never this policy's."""
    import ipaddress

    return ConnectionPolicy(
        name="private-boundary-evidence",
        allowed_schemes=frozenset({"http", "https"}),
        allowed_ports=frozenset(range(1, 65536)),
        explicit_private_allowlist=tuple(
            ipaddress.ip_network(n)
            for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "fc00::/7")
        ),
    )


class _Listener:
    """A loopback TCP listener that counts the connections it accepts."""

    def __init__(self, declared: set[tuple[str, int]]) -> None:
        self.count = 0
        for _ in range(64):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind((_LOOPBACK, 0))
            if (_LOOPBACK, sock.getsockname()[1]) not in declared:
                break
            sock.close()
        else:
            raise OSError("no undeclared loopback port")
        sock.listen(16)
        sock.settimeout(0.05)
        self._sock = sock
        self.port: int = sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            self.count += 1
            conn.close()

    def settle(self, want: int, hundredths: int = 150) -> int:
        """The connection count once it reaches `want` or the time passes. A connection made
        before a dial returned is already queued, so it is counted within milliseconds."""
        for _ in range(hundredths):
            if self.count >= want:
                break
            self._stop.wait(0.01)
        return self.count

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)
        self._sock.close()


def _closing(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        close()


def _entry(surface: str) -> Callable[[str, float], Any]:
    """The boundary function every caller of `surface` goes through, as `call(url, timeout)`.
    No product wrapper is imported here: several are not wired into the product, and the
    proof that product code reaches its destinations only through these functions is the
    FTF-H027-P4c-B sweep, not this collector."""
    function = BOUNDARY_ENTRY_FUNCTIONS[surface]
    policy = _policy()
    if function == "guarded_fetch_in_boundary":
        return lambda url, t: pb.guarded_fetch_in_boundary(url, policy, surface=surface, timeout=t)
    if function == "guarded_stream_fetch_in_boundary":
        return lambda url, t: pb.guarded_stream_fetch_in_boundary(
            url, policy, surface=surface, method="GET", timeout=t
        )
    if function == "urlopen_in_boundary":
        return lambda url, t: pb.urlopen_in_boundary(
            urllib.request.Request(url),  # noqa: S310 -- http(s) only, see `_dial`
            boundary=_runtime(),
            surface=surface,
            timeout=t,
        )
    if function == "send_boundary_telemetry":
        return lambda url, t: pb.send_boundary_telemetry(
            _runtime(),
            url,
            "log",
            {"level": "info", "message_code": "boundary_evidence_probe"},
            timeout=t,
            **pb.boundary_profiles(_runtime()),
        )
    raise KeyError(surface)


def _runtime() -> pb.PrivateBoundary:
    boundary = pb.runtime_private_boundary()
    if boundary is None:
        raise pb.InvalidBoundaryRequestError("no private boundary is enforced")
    return boundary


def _refusal_types(surface: str) -> tuple[type[BaseException], ...]:
    """The typed refusal the surface's boundary function raises for an undeclared destination."""
    function = BOUNDARY_ENTRY_FUNCTIONS[surface]
    if function in ("guarded_fetch_in_boundary", "guarded_stream_fetch_in_boundary"):
        return (OutboundPolicyError,)
    if function == "require_browser_origin_in_boundary":
        return (BrowserOriginNotPermittedError,)
    return pb.BOUNDARY_REFUSALS


def _host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


# Why a dial that was not refused did not reach its destination, by the first class below that
# appears anywhere in the failure's exception chain. Nothing is inferred from a message, and a
# failure of no listed class is `unclassified`, never guessed.
_CAUSES: tuple[tuple[type[BaseException], str], ...] = (
    (ssl.SSLCertVerificationError, "tls_untrusted"),
    (ssl.SSLError, "tls_other"),
    (socket.gaierror, "name_not_resolved"),
    (ConnectionRefusedError, "connection_refused"),
    (ConnectionResetError, "connection_reset"),
    (pb.BoundaryDeadlineError, "timed_out"),
    (TimeoutError, "timed_out"),
)
_CHAIN_LIMIT = 8


def _cause(exc: BaseException) -> str:
    """The cause class of a failed dial (the boundary raises `from None`, which keeps the
    original failure as the context; urllib keeps it as `reason`)."""
    chain: list[BaseException] = []
    link: BaseException | None = exc
    while link is not None and len(chain) < _CHAIN_LIMIT and all(link is not c for c in chain):
        chain.append(link)
        reason = getattr(link, "reason", None)
        link = reason if isinstance(reason, BaseException) else link.__cause__ or link.__context__
    for kind, name in _CAUSES:
        if any(isinstance(c, kind) for c in chain):
            return name
    return "unclassified"


def _unreachable(exc: BaseException) -> str:
    return f"unreachable:{_cause(exc)}"


def _dial(surface: str, scheme: str, host: str, port: int) -> str:
    """One dial through the surface's boundary function: `reached`, `refused` or
    `unreachable:<cause class>`."""
    try:
        if surface == "browser":
            require_browser_origin_in_boundary(f"{scheme}://{_host(host)}:{port}", _runtime())
            return "reached"
        if surface == "history" or scheme not in ("http", "https"):
            # Plain TCP (PostgreSQL, Temporal): the boundary's own TCP entry point, which the
            # readiness probes and the pinned database engine use.
            pb.connect_in_boundary(_runtime(), surface, scheme, host, port, DIAL_TIMEOUT_S).close()
            return "reached"
        call = _entry(surface)
    except pb.BoundaryTransportError as exc:
        return _unreachable(exc)
    except _DIRECT_REFUSALS:
        # The start check and the boundary's TCP function raise the boundary's own refusals,
        # whatever the surface (the guarded HTTP functions below raise the guard's).
        return "refused"
    except OSError as exc:
        return _unreachable(exc)
    try:
        _closing(call(f"{scheme}://{_host(host)}:{port}/", DIAL_TIMEOUT_S))
    except urllib.error.HTTPError:
        return "reached"  # an HTTP status is an answer from the destination
    except pb.BoundaryTransportError as exc:
        return _unreachable(exc)
    except _refusal_types(surface):
        return "refused"
    except Exception as exc:  # noqa: BLE001 -- any transport failure is "not reached", never a pass
        return _unreachable(exc)
    return "reached"


def _control(listener: _Listener) -> bool:
    """A dial with no boundary reaches the listener: a zero count means something."""
    before = listener.count
    # The destination is only ever the collector's own listener: the port comes from the
    # listener's socket object here, never from a caller, and the host is the loopback literal
    # it bound.
    host, port = listener._sock.getsockname()[:2]
    if host != _LOOPBACK:
        return False
    try:
        socket.create_connection((_LOOPBACK, port), timeout=2).close()
    except OSError:
        return False
    return listener.settle(before + 1) > before


def _refused_check(surface: str, listener: _Listener) -> tuple[str, dict[str, Any]]:
    before = listener.count
    outcome = _dial(surface, "tcp" if surface == "history" else "http", _LOOPBACK, listener.port)
    connections = listener.settle(before + 1, 15) - before
    control = _control(listener)
    detail = {"outcome": outcome, "connections": connections, "control_reached": control}
    if outcome == "refused" and connections == 0 and control:
        return "refused_no_connection", detail
    if outcome != "refused":
        return "not_refused", detail
    return ("connection_reached_listener" if connections else "control_dial_failed"), detail


def _counted(
    before: dict[tuple[str, str], int], after: dict[tuple[str, str], int]
) -> dict[str, int]:
    """What the boundary counted between two reads of its counters, as {"surface/code": n}."""
    return {
        f"{surface}/{code}": n - before.get((surface, code), 0)
        for (surface, code), n in sorted(after.items())
        if n != before.get((surface, code), 0)
    }


_COUNTED_SURFACES = tuple(s for s in BOUNDARY_EVIDENCE_SURFACES if s != "browser")


def _counter_check(counted: dict[str, dict[str, int]]) -> tuple[str, dict[str, Any]]:
    """`counted` when every egress surface's refused dial added exactly one count, on that surface
    under one code, and nothing else was counted during that dial."""
    uncounted = sorted(
        surface
        for surface in _COUNTED_SURFACES
        if len(delta := counted.get(surface, {})) != 1
        or next(iter(delta.values())) != 1
        or not next(iter(delta)).startswith(f"{surface}/")
    )
    totals = {f"{s}/{c}": n for (s, c), n in sorted(pb.refusal_counts().items())}
    detail = {
        "counted": counted,
        "uncounted": uncounted,
        "not_counted": {"browser": "ingress: the start check refuses an origin, no egress"},
        "counters": totals,
    }
    return (COUNTED if not uncounted else "not_counted"), detail


def _browser_refused_check(listener: _Listener) -> tuple[str, dict[str, Any]]:
    outcome = _dial("browser", "http", _LOOPBACK, listener.port)
    detail = {"outcome": outcome, "ingress": True}
    return ("refused_no_connection" if outcome == "refused" else "not_refused"), detail


def _routed_check(surface: str, boundary: pb.PrivateBoundary) -> tuple[str, dict[str, Any]]:
    endpoints = boundary.surfaces[surface]
    if not endpoints:
        return NONE_DECLARED, {"declared": 0}
    results = {}
    for endpoint in endpoints:
        port = endpoint.port
        if surface == "browser" and port == {"http": 80, "https": 443}.get(endpoint.scheme):
            # An origin leaves its default port out; the start check reads it that way.
            outcome = _dial_browser_default(endpoint.scheme, endpoint.host)
        else:
            outcome = _dial(surface, endpoint.scheme, endpoint.host, port)
        results[endpoint.name] = outcome
    reached = sum(1 for outcome in results.values() if outcome == "reached")
    return f"{reached}/{len(endpoints)}", {"declared": len(endpoints), "results": results}


def _dial_browser_default(scheme: str, host: str) -> str:
    try:
        require_browser_origin_in_boundary(f"{scheme}://{_host(host)}", _runtime())
    except BrowserOriginNotPermittedError:
        return "refused"
    return "reached"


def _lookup(name: str) -> list[str]:
    """The addresses the deployment's own resolver gives for `name`."""
    found = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
    return sorted({str(item[4][0]) for item in found})


def _dns_check(declared_hosts: set[str]) -> tuple[str, dict[str, Any]]:
    """Ask the deployment's own resolver for a public name the manifest does not declare."""
    if PUBLIC_NAME in declared_hosts:
        return "not_run", {"reason": "the probe name is declared in the manifest"}
    answer: dict[str, Any] = {"name": PUBLIC_NAME}

    def resolve() -> None:
        try:
            answer["addresses"] = _lookup(PUBLIC_NAME)
        except OSError as exc:
            answer["error"] = type(exc).__name__

    thread = threading.Thread(target=resolve, daemon=True)
    thread.start()
    thread.join(10)
    if thread.is_alive():
        answer["error"] = "timeout"
    if answer.get("addresses"):
        return "answered", answer
    return "no_answer", answer


def collect(out_dir: Path) -> Path:
    """Collect the evidence for the process's private boundary and write it under `out_dir`."""
    path = os.environ.get(pb.BOUNDARY_ENV_VAR)
    boundary = pb.runtime_private_boundary()
    if path is None or boundary is None:
        raise pb.InvalidBoundaryRequestError("no private boundary is enforced")
    manifest = Path(path).read_bytes()
    declared = {(e.host, e.port) for eps in boundary.surfaces.values() for e in eps}
    raw: dict[str, bytes] = {BOUNDARY_MANIFEST_RAW: manifest}
    checks: list[dict[str, Any]] = []

    def add(check_id: str, observed: str, detail: dict[str, Any]) -> None:
        name = f"{check_id}.json"
        raw[name] = json.dumps({"check_id": check_id, **detail}, sort_keys=True).encode()
        check: dict[str, Any] = {"check_id": check_id, "observed": observed}
        if observed == "not_run":
            check["reason"] = str(detail.get("reason", "not run"))
        else:
            check["ref"] = name
        checks.append(check)

    reloaded = pb.load_private_boundary(path)
    bound = (reloaded.boundary_id, reloaded.digest) == (boundary.boundary_id, boundary.digest)
    add("manifest_bound", "bound" if bound else "manifest_changed_since_start", {"bound": bound})
    listener = _Listener(declared)
    counted: dict[str, dict[str, int]] = {}
    try:
        for surface in BOUNDARY_EVIDENCE_SURFACES:
            if surface == "browser":
                add(f"{surface}_refused", *_browser_refused_check(listener))
            else:
                before = pb.refusal_counts()
                add(f"{surface}_refused", *_refused_check(surface, listener))
                counted[surface] = _counted(before, pb.refusal_counts())
            add(f"{surface}_routed", *_routed_check(surface, boundary))
    finally:
        listener.close()
    add("blocked_egress_counted", *_counter_check(counted))
    add("dns_forwarding_closed", *_dns_check({host for host, _ in declared}))
    return write_probe_evidence(
        out_dir,
        BOUNDARY_PROBE,
        checks,
        raw,
        hashlib.sha256(manifest).hexdigest(),
        subject={"boundary_id": boundary.boundary_id, "boundary_digest": boundary.digest},
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect private-boundary evidence.")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    if pb.BOUNDARY_ENV_VAR not in os.environ:
        print("private boundary not enforced: SOVRA_PRIVATE_BOUNDARY is unset", file=sys.stderr)
        return 2
    try:
        with contextlib.redirect_stdout(sys.stderr):
            path = collect(args.out)
    except (pb.PrivacyBoundaryError, ZeroEgressReportError, OSError, ValueError) as exc:
        print(f"private boundary evidence not collected: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"evidence": str(path)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
