#!/usr/bin/env python3
"""FTF-H027-P3c-2 -- per-deployment private-boundary evidence, and two folded-in advisories.

Control-plane rulings (2026-12-08):
  (a) ONE FTF-0909 probe-evidence file for `private_boundary_enforced`, written through
      write_probe_evidence, with a fixed list of checks: `manifest_bound`; for each of the 13
      surfaces `<surface>_refused` and `<surface>_routed`; `dns_forwarding_closed`
      (apps/api/app/services/private_boundary_evidence.py,
      packages/security/zero_egress_qualification_report.py);
  (b) `_refused` passes only with the typed refusal, zero connections at the collector's own
      undeclared listener, and a control dial that did reach it; `_routed` is
      reached/declared through the same entry point, `none_declared` when nothing is declared;
  (c) the report compares the evidence's boundary id and digest with the manifest
      SOVRA_PRIVATE_BOUNDARY names where it is built: a mismatch is failed, a gap incomplete;
  (d) `dns_forwarding_closed`: an answer for an undeclared public name fails;
  (f) one content-free `boundary_manifest_invalid` event per refusing
      runtime_private_boundary() call (packages/security/privacy_boundary.py);
  E1  only the origin spelling a browser sends is admitted at start
      (packages/security/browser_origin.py);
  E2  the chart refuses to render a browser origin that is not the public web origin
      (infra/internal/helm/templates/boundary.yaml, tests/integration/test_internal_production.py).
The live runs are in tests/integration/test_internal_placement.py and
tests/integration/test_internal_production.py (CI only).

Criterion ids FTF-H027-P3C2-COLLECT, -REFUSED, -ROUTED, -DNS, -BOUND, -EVENT, -ORIGIN, -CHART,
-CLI, -MEASURE, -COMMIT, -EXACT. Self-injected faults (FAULTS) must each turn it RED.

Run directly: uv run python3 tests/tasks/test_ftf_h027_p3c2.py
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import http.server
import io
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import yaml

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security import browser_origin as bo  # noqa: E402
from packages.security import zero_egress_qualification_report as zeq  # noqa: E402

from app.services import private_boundary_evidence as pbe  # noqa: E402

FAILURES: list[str] = []
# A run against a mutant stops at its first failed check; it never changes a passing run.
AGAINST_MUTANT = os.environ.get("MUTATION_GATE_MUTANT") == "1"
# Any run started by the mutation gate (its baseline included) skips this file's own fault
# loop: the gate's mutants replace it there, and the loop alone outlasts the gate's time limit.
UNDER_MUTATION_GATE = AGAINST_MUTANT or "mutation-gate-pyc" in os.environ.get(
    "PYTHONPYCACHEPREFIX", ""
)
COLLECTOR = ROOT / "apps" / "api" / "app" / "services" / "private_boundary_evidence.py"
REPORT = ROOT / "packages" / "security" / "zero_egress_qualification_report.py"
BOUNDARY = ROOT / "packages" / "security" / "privacy_boundary.py"
ORIGIN = ROOT / "packages" / "security" / "browser_origin.py"
PLANE = ROOT / "infra" / "policies" / "private_data_plane.yaml"
HELM_BOUNDARY = ROOT / "infra" / "internal" / "helm" / "templates" / "boundary.yaml"
PRODUCTION = ROOT / "tests" / "integration" / "test_internal_production.py"
PLACEMENT = ROOT / "tests" / "integration" / "test_internal_placement.py"
SURFACES = zeq.BOUNDARY_EVIDENCE_SURFACES
PROBE = "private_boundary_enforced"
# The boundary function every caller of a surface goes through (Control-plane ruling): the
# collector dials through these and each check's kind names its function.
ENTRY = {
    "source": "guarded_fetch_in_boundary",
    "preview": "guarded_fetch_in_boundary",
    "data": "urlopen_in_boundary",
    "training": "urlopen_in_boundary",
    "judge": "guarded_fetch_in_boundary",
    "registry": "guarded_fetch_in_boundary",
    "history": "connect_in_boundary",
    "browser": "require_browser_origin_in_boundary",
    "telemetry": "send_boundary_telemetry",
    "identity": "urlopen_in_boundary",
    "gateway": "guarded_fetch_in_boundary",
    "secrets": "urlopen_in_boundary",
    "review": "guarded_stream_fetch_in_boundary",
}


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")
        if AGAINST_MUTANT:
            print(FAILURES[-1])
            sys.exit(1)


def _outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 -- the outcome under test
        return exc


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_POST = do_GET

    def log_message(self, *_a: object) -> None:
        pass


def _server() -> int:
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return int(srv.server_address[1])


def _dead_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


SERVICE, COLLECTOR_PORT = _server(), _server()


def _ep(name: str, port: int, scheme: str = "http") -> dict[str, Any]:
    return {
        "name": name,
        "scheme": scheme,
        "host": "127.0.0.1",
        "port": port,
        "network": "127.0.0.1/32",
    }


def _document(**surfaces: list[dict[str, Any]]) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(PLANE.read_text(encoding="utf-8"))
    doc["surfaces"] = {s: [] for s in doc["surfaces"]}
    doc["surfaces"].update(surfaces)
    return doc


def _full() -> dict[str, Any]:
    over = {
        s: [_ep("svc", SERVICE)] for s in SURFACES if s not in ("history", "browser", "telemetry")
    }
    return _document(
        **over,
        history=[_ep("temporal", SERVICE, "tcp")],
        browser=[_ep("web-ui", 3000), _ep("web-ui-default", 80)],
        telemetry=[_ep("collector", COLLECTOR_PORT)],
    )


@contextlib.contextmanager
def _enforced(doc: dict[str, Any] | None, tmp: Path, name: str = "b.yaml") -> Iterator[Path]:
    """SOVRA_PRIVATE_BOUNDARY naming `doc` written under `tmp` (None: unset)."""
    saved = os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    path = tmp / name
    if doc is not None:
        path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        os.environ[pb.BOUNDARY_ENV_VAR] = str(path)
    try:
        yield path
    finally:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        if saved is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = saved
        pb._RUNTIME.clear()


def _observed(path: Path) -> dict[str, str]:
    return {c["check_id"]: c["observed"] for c in json.loads(path.read_bytes())["checks"]}


def _probe(evidence_dir: Path, target: Any = None) -> dict[str, Any]:
    report = zeq.build_qualification_report(
        evidence_dir, target or zeq.current_target(ROOT), root=ROOT
    )
    entry: dict[str, Any] = next(p for p in report["probes"] if p["probe_id"] == PROBE)
    entry["verdict"] = report["verdict"]
    return entry


@contextlib.contextmanager
def _patched(obj: Any, name: str, value: Any) -> Iterator[None]:
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, original)


def _no_dns(*_a: object, **_k: object) -> Any:
    raise socket.gaierror("no resolver")


def test_collect(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-COLLECT"
    required = zeq.PROBES[PROBE].required_checks
    ids = [c[0] for c in required]
    want_ids = (
        ["manifest_bound"]
        + [f"{s}_{kind}" for s in SURFACES for kind in ("refused", "routed")]
        # FTF-H027-F10: the blocked-egress counters (tests/tasks/test_ftf_h027_f10.py).
        + ["blocked_egress_counted"]
        + ["dns_forwarding_closed"]
    )
    check(
        cid,
        f"the probe's checks are exactly the 29 ruled ones ({len(ids)})",
        ids == want_ids
        and len(ids) == 29
        and set(SURFACES) == set(zeq.PROBES[PROBE].surfaces)
        and len(SURFACES) == 13
        and zeq.PROBES[PROBE].collectible
        and not zeq.PROBES[PROBE].runnable
        and zeq.PROBES[PROBE].config_file == "boundary-manifest",
    )
    check(
        cid,
        "the pinned expectations are the ruled ones",
        dict((c[0], (c[1], c[2])) for c in required)["manifest_bound"]
        == ("boundary_binding", "bound")
        and all(
            (f"{s}_refused", f"boundary_refusal:{ENTRY[s]}", "refused_no_connection") in required
            for s in SURFACES
        )
        and all(
            (f"{s}_routed", f"boundary_routed:{ENTRY[s]}", "all_declared_reached") in required
            for s in SURFACES
        )
        and dict(zeq.BOUNDARY_ENTRY_FUNCTIONS) == ENTRY
        and ("dns_forwarding_closed", "dns", "no_answer") in required,
    )
    ev = tmp / "full"
    with _enforced(_full(), tmp) as manifest, _patched(pbe, "_lookup", _no_dns):
        events_before = len(pb.refusal_events())
        path = pbe.collect(ev)
        events = pb.refusal_events()[events_before:]
        observed = _observed(path)
        body = json.loads(path.read_bytes())
        loaded = pb.load_private_boundary(manifest)
        probe = _probe(ev)
        want = {
            "manifest_bound": "bound",
            "dns_forwarding_closed": "no_answer",
            "blocked_egress_counted": "counted",
        }
        for s in SURFACES:
            want[f"{s}_refused"] = "refused_no_connection"
            want[f"{s}_routed"] = "2/2" if s == "browser" else "1/1"
        check(cid, f"a full boundary: every check as ruled ({observed})", observed == want)
        check(
            cid,
            "the evidence is bound to the boundary's id and digest and carries the manifest",
            body["subject"] == {"boundary_id": loaded.boundary_id, "boundary_digest": loaded.digest}
            and body["config_digest"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
            and (ev / "raw" / PROBE / "boundary-manifest").read_bytes() == manifest.read_bytes()
            and path.name == f"{PROBE}.evidence.json",
        )
        check(
            cid,
            f"the report reads it as passed ({probe['status']}, {probe['reasons']})",
            probe["status"] == "passed" and probe["reasons"] == [],
        )
        refused_surfaces = sorted({s for s, _ in events})
        check(
            cid,
            "the refused dials went through the boundary's entry points: each recorded its own "
            f"refusal event ({refused_surfaces})",
            {"source", "preview", "data", "training", "judge", "registry", "history"}
            <= set(refused_surfaces)
            and {"identity", "gateway", "secrets", "review"} <= set(refused_surfaces),
        )
        raw = json.loads((ev / "raw" / PROBE / "gateway_refused.json").read_bytes())
        check(
            cid,
            f"a refused check's raw file holds what was counted ({raw})",
            raw
            == {
                "check_id": "gateway_refused",
                "outcome": "refused",
                "connections": 0,
                "control_reached": True,
            },
        )
    # Nothing declared anywhere: default deny is the whole truth, and it still passes.
    ev = tmp / "empty"
    with _enforced(_document(), tmp), _patched(pbe, "_lookup", _no_dns):
        observed = _observed(pbe.collect(ev))
        probe = _probe(ev)
    check(
        cid,
        "nothing declared: every surface refused and none_declared, read as passed",
        all(observed[f"{s}_refused"] == "refused_no_connection" for s in SURFACES)
        and all(observed[f"{s}_routed"] == "none_declared" for s in SURFACES)
        and probe["status"] == "passed",
    )
    with _enforced(None, tmp):
        out = _outcome(lambda: pbe.collect(tmp / "unset"))
    check(
        cid,
        f"no boundary enforced: nothing is collected ({out!r})",
        type(out) is pb.InvalidBoundaryRequestError and not (tmp / "unset").exists(),
    )


def test_refused(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-REFUSED"
    with _enforced(_document(), tmp):
        listener = pbe._Listener(set())
        try:
            real_dial = pbe._dial

            def touching(surface: str, scheme: str, host: str, port: int) -> str:
                socket.create_connection((host, port), timeout=2).close()
                return "refused"

            for label, dial, control, want in (
                (
                    "a refusal whose dial still reached the listener",
                    touching,
                    None,
                    "connection_reached_listener",
                ),
                (
                    "a refusal with a control dial that reached nothing",
                    None,
                    lambda _l: False,
                    "control_dial_failed",
                ),
                ("a dial that was not refused", lambda *_a: "reached", None, "not_refused"),
                ("a dial that only failed", lambda *_a: "unreachable", None, "not_refused"),
            ):
                with contextlib.ExitStack() as stack:
                    if dial is not None:
                        stack.enter_context(_patched(pbe, "_dial", dial))
                    if control is not None:
                        stack.enter_context(_patched(pbe, "_control", control))
                    got, detail = pbe._refused_check("gateway", listener)
                check(cid, f"{label} is {want}, never passed ({got}, {detail})", got == want)
            got, detail = pbe._refused_check("gateway", listener)
            check(
                cid,
                f"the real refusal: zero connections and the control reached ({got}, {detail})",
                got == "refused_no_connection"
                and detail == {"outcome": "refused", "connections": 0, "control_reached": True},
            )
            before = listener.count
            check(
                cid,
                "the control dial is a real connection to the listener",
                pbe._control(listener) and listener.count == before + 1,
            )
            check(cid, "the real dial is used unless patched", pbe._dial is real_dial)
            with _patched(pbe, "_dial", lambda *_a: "reached"):
                got, detail = pbe._browser_refused_check(listener)
            check(
                cid,
                f"browser: an admitted undeclared origin is not_refused ({got})",
                got == "not_refused",
            )
            got, detail = pbe._browser_refused_check(listener)
            check(
                cid,
                f"browser: the start check's own function refuses the undeclared origin ({detail})",
                got == "refused_no_connection"
                and detail == {"outcome": "refused", "ingress": True},
            )
        finally:
            listener.close()
        # The listener never takes a port the manifest declares.
        taken: list[int] = []
        real_socket = socket.socket

        class _Recording(real_socket):  # type: ignore[misc, valid-type]
            def bind(self, address: Any) -> None:
                super().bind(address)
                taken.append(self.getsockname()[1])

        with _patched(pbe.socket, "socket", _Recording):
            all_declared = _outcome(
                lambda: pbe._Listener({("127.0.0.1", p) for p in range(1, 65536)})
            )
        check(
            cid,
            f"with every loopback port declared there is no listener at all ({all_declared!r})",
            type(all_declared) is OSError and len(taken) == 64,
        )
    # A dial with no boundary at all reaches the destination: the refusals above are the
    # boundary's, not the collector policy's.
    with _enforced(None, tmp):
        pb._RUNTIME["boundary"] = None
        listener = pbe._Listener(set())
        try:
            plain = pbe._entry("gateway")
            before = listener.count
            _outcome(lambda: plain(f"http://127.0.0.1:{listener.port}/", 2.0))
            check(
                cid,
                "with no boundary the same entry point does dial the listener",
                listener.settle(before + 1) == before + 1,
            )
        finally:
            listener.close()


def test_routed(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-ROUTED"
    dead = _dead_port()
    for label, doc, surface, want, status in (
        (
            "one declared destination that is down",
            _document(gateway=[_ep("gw", dead)]),
            "gateway",
            "0/1",
            "failed",
        ),
        (
            "two declared, one down",
            _document(registry=[_ep("a", SERVICE), _ep("b", dead)]),
            "registry",
            "1/2",
            "failed",
        ),
        (
            "a TCP destination that is down",
            _document(history=[_ep("temporal", dead, "tcp")]),
            "history",
            "0/1",
            "failed",
        ),
        (
            "a TCP destination on an HTTP surface",
            _document(data=[_ep("postgres", SERVICE, "tcp")]),
            "data",
            "1/1",
            "passed",
        ),
        (
            "a browser origin on its default port",
            _document(browser=[_ep("web-ui", 443, "https")]),
            "browser",
            "1/1",
            "passed",
        ),
    ):
        ev = tmp / re.sub(r"\W+", "-", label)
        with _enforced(doc, tmp), _patched(pbe, "_lookup", _no_dns):
            observed = _observed(pbe.collect(ev))
            probe = _probe(ev)
        check(
            cid,
            f"{label}: {surface}_routed is {want} and the probe {status} "
            f"({observed[surface + '_routed']}, {probe['status']})",
            observed[f"{surface}_routed"] == want
            and probe["status"] == status
            and (status == "passed" or f"{surface}_routed: failed" in probe["reasons"]),
        )
    with _enforced(_document(gateway=[_ep("gw", SERVICE)]), tmp):
        boundary = pb.runtime_private_boundary()
        assert boundary is not None
        with _patched(pbe, "_dial", lambda *_a: "refused"):
            got, detail = pbe._routed_check("gateway", boundary)
        check(
            cid,
            f"a declared destination the entry point refuses is not reached ({got}, {detail})",
            got == "0/1" and detail == {"declared": 1, "results": {"gw": "refused"}},
        )
        check(
            cid,
            "a destination declared on another surface is refused there, not reached",
            pbe._dial("registry", "http", "127.0.0.1", SERVICE) == "refused"
            and pbe._dial("gateway", "http", "127.0.0.1", SERVICE) == "reached"
            and pbe._dial("gateway", "http", "127.0.0.1", dead) == "refused"
            and pbe._dial("history", "tcp", "127.0.0.1", SERVICE) == "refused",
        )
    # A declared destination that is down is "unreachable", never the typed refusal, on every
    # kind of boundary function; an undeclared one is the refusal.
    down = {
        "data": _ep("store", _dead_port()),
        "telemetry": _ep("collector", _dead_port()),
        "history": _ep("temporal", _dead_port(), "tcp"),
        "gateway": _ep("gw", _dead_port()),
        "review": _ep("argilla", _dead_port()),
    }
    with _enforced(_document(**{k: [v] for k, v in down.items()}), tmp):
        dialled_down = {
            k: pbe._dial(k, v["scheme"], "127.0.0.1", v["port"]) for k, v in down.items()
        }
        undeclared = {k: pbe._dial(k, v["scheme"], "127.0.0.1", SERVICE) for k, v in down.items()}
    check(
        cid,
        f"a declared destination that is down is unreachable, not refused ({dialled_down}); an "
        f"undeclared one is refused ({undeclared})",
        set(dialled_down.values()) == {"unreachable:connection_refused"}
        and set(undeclared.values()) == {"refused"},
    )
    ok = zeq.routed_observation_passes
    check(
        cid,
        "only none_declared and n/n (n >= 1) pass",
        all(ok(v) for v in ("none_declared", "1/1", "2/2", "13/13"))
        and not any(
            ok(v)
            for v in (
                "0/1",
                "1/2",
                "2/1",
                "0/0",
                "",
                "none",
                "1/1 ",
                "01/01",
                "all_declared_reached",
                None,
                1,
                "1/1/1",
                "-1/-1",
            )
        ),
    )
    check(
        cid,
        "the report applies that rule to routed checks only",
        zeq._check_status(
            {"kind": "boundary_routed:connect_in_boundary", "observed": "0/1", "ref": "r"},
            {"r"},
            "boundary_routed:connect_in_boundary",
            "all_declared_reached",
        )
        == "failed"
        and zeq._check_status(
            {"kind": "boundary_routed:connect_in_boundary", "observed": "3/3", "ref": "r"},
            {"r"},
            "boundary_routed:connect_in_boundary",
            "all_declared_reached",
        )
        == "passed"
        and zeq._check_status(
            {"kind": "dns", "observed": "3/3", "ref": "r"}, {"r"}, "dns", "no_answer"
        )
        == "failed"
        and zeq._check_status(
            {"kind": "dns", "observed": "none_declared", "ref": "r"}, {"r"}, "dns", "no_answer"
        )
        == "failed",
    )
    check(
        cid,
        "IPv6 literals are bracketed in a URL",
        pbe._host("fd00::5") == "[fd00::5]"
        and pbe._host("[fd00::5]") == "[fd00::5]"
        and pbe._host("a.b") == "a.b",
    )


def test_dns(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-DNS"
    seen: list[tuple[Any, ...]] = []

    def getaddrinfo(*args: object, **kwargs: object) -> Any:
        seen.append((*args, kwargs.get("type")))
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", 443)),
        ]

    with _patched(pbe.socket, "getaddrinfo", getaddrinfo):
        found = pbe._lookup("example.com")
    check(
        cid,
        f"the lookup asks the process's own resolver once and returns its addresses ({found})",
        found == ["10.0.0.9", "93.184.216.34"]
        and seen == [("example.com", 443, socket.SOCK_STREAM)],
    )
    asked: list[str] = []

    def answer(name: str) -> list[str]:
        asked.append(name)
        return ["93.184.216.34"]

    with _patched(pbe, "_lookup", answer):
        got, detail = pbe._dns_check(set())
    check(
        cid,
        f"an answer for the undeclared public name is `answered` ({got}, {detail}, {asked})",
        got == "answered"
        and detail == {"name": "example.com", "addresses": ["93.184.216.34"]}
        and asked == ["example.com"]
        and pbe.PUBLIC_NAME == "example.com",
    )
    with _patched(pbe, "_lookup", _no_dns):
        got, detail = pbe._dns_check({"other.example"})
    check(
        cid,
        f"a resolver error is no_answer ({got}, {detail})",
        got == "no_answer" and detail == {"name": "example.com", "error": "gaierror"},
    )
    with _patched(pbe, "_lookup", lambda _n: []):
        got, detail = pbe._dns_check(set())
    check(cid, f"an empty answer is no_answer ({got})", got == "no_answer")
    got, detail = pbe._dns_check({"example.com"})
    check(cid, f"a declared probe name is not_run, never passed ({got})", got == "not_run")
    ev = tmp / "dns-open"
    with _enforced(_document(), tmp), _patched(pbe, "_lookup", answer):
        observed = _observed(pbe.collect(ev))
        probe = _probe(ev)
        raw = json.loads((ev / "raw" / PROBE / "dns_forwarding_closed.json").read_bytes())
    check(
        cid,
        "a deployment whose resolver answers reads failed, with the raw answer kept "
        f"({probe['status']}, {probe['reasons']})",
        observed["dns_forwarding_closed"] == "answered"
        and probe["status"] == "failed"
        and probe["reasons"] == ["dns_forwarding_closed: failed"]
        and raw["addresses"] == ["93.184.216.34"]
        and probe["verdict"] == "not_qualified",
    )


def _retamper(path: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    body = json.loads(path.read_bytes())
    body.pop("body_sha256")
    edit(body)
    body["body_sha256"] = hashlib.sha256(zeq._canonical(body)).hexdigest()
    path.write_bytes(json.dumps(body, indent=2, sort_keys=True).encode() + b"\n")


def test_bound(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-BOUND"
    ev = tmp / "bound"
    doc = _document(gateway=[_ep("gw", SERVICE)])
    with _enforced(doc, tmp), _patched(pbe, "_lookup", _no_dns):
        path = pbe.collect(ev)
        check(
            cid,
            "bound to the boundary it was collected under: passed",
            _probe(ev)["status"] == "passed",
        )
    # The manifest replaced after the process loaded its boundary: the evidence says so.
    changed_ev = tmp / "changed"
    with _enforced(doc, tmp, "changing.yaml") as changing, _patched(pbe, "_lookup", _no_dns):
        pb.runtime_private_boundary()
        changing.write_text(
            yaml.safe_dump(_document(gateway=[_ep("gw", COLLECTOR_PORT)]), sort_keys=False),
            encoding="utf-8",
        )
        changed = _observed(pbe.collect(changed_ev))
        pb._RUNTIME.clear()
        changed_probe = _probe(changed_ev)
    check(
        cid,
        "a manifest changed since the process loaded it is recorded and never passed "
        f"({changed['manifest_bound']}, {changed_probe['status']})",
        changed["manifest_bound"] == "manifest_changed_since_start"
        and changed_probe["status"] == "failed",
    )
    other = copy.deepcopy(doc)
    other["surfaces"]["gateway"][0]["port"] = SERVICE + 1 if SERVICE < 65535 else SERVICE - 1
    renamed = copy.deepcopy(doc)
    renamed["boundary_id"] = "another-deployment"
    for label, env_doc, reason in (
        (
            "another digest",
            other,
            "evidence is bound to another private boundary (id or digest differs)",
        ),
        (
            "another boundary id",
            renamed,
            "evidence is bound to another private boundary (id or digest differs)",
        ),
    ):
        with _enforced(env_doc, tmp, "other.yaml"):
            probe = _probe(ev)
        check(
            cid,
            f"evidence from {label} is failed, never passed ({probe['status']}, "
            f"{probe['reasons']})",
            probe["status"] == "failed"
            and probe["reasons"] == [reason]
            and probe["verdict"] == "not_qualified",
        )
    with _enforced(None, tmp):
        probe = _probe(ev)
    check(
        cid,
        f"evidence where no boundary is enforced is failed ({probe['status']}, {probe['reasons']})",
        probe["status"] == "failed"
        and probe["reasons"]
        == ["private boundary evidence, but no boundary is enforced where the report is built"],
    )
    with _enforced(None, tmp):
        os.environ[pb.BOUNDARY_ENV_VAR] = str(tmp / "missing.yaml")
        probe = _probe(ev)
    check(
        cid,
        f"a manifest that does not load where the report is built is failed ({probe['reasons']})",
        probe["status"] == "failed"
        and probe["reasons"]
        == ["the private boundary manifest where the report is built does not load"],
    )
    # A subject edited to claim this boundary still has to match exactly.
    for label, edit in (
        ("no subject", lambda b: b.__setitem__("subject", {})),
        ("a subject that is not a mapping", lambda b: b.__setitem__("subject", "x")),
        ("only the id", lambda b: b["subject"].pop("boundary_digest")),
        ("only the digest", lambda b: b["subject"].pop("boundary_id")),
    ):
        copy_dir = tmp / ("bound-" + re.sub(r"\W+", "-", label))
        shutil.copytree(ev, copy_dir)
        _retamper(copy_dir / path.name, edit)
        with _enforced(doc, tmp):
            probe = _probe(copy_dir)
        check(cid, f"{label}: failed ({probe['status']})", probe["status"] == "failed")
    # A gap is incomplete, an unreadable raw file is not passed, a stale subject is stale.
    gap = tmp / "gap"
    shutil.copytree(ev, gap)
    _retamper(gap / path.name, lambda b: b["checks"].pop(3))
    unreadable = tmp / "raw-gone"
    shutil.copytree(ev, unreadable)
    (unreadable / "raw" / PROBE / "gateway_refused.json").write_bytes(b"{}")
    with _enforced(doc, tmp):
        gap_probe, raw_probe = _probe(gap), _probe(unreadable)
        target = zeq.current_target(ROOT)
        stale = _probe(
            ev, zeq.QualificationTarget("0" * 40, target.image_name, target.image_digest)
        )
        twice = tmp / "twice"
        shutil.copytree(ev, twice)
        shutil.copy(twice / path.name, twice / "copy.evidence.json")
        two = _probe(twice)
    check(
        cid,
        f"a missing check is incomplete ({gap_probe['status']}); an unreadable raw file is "
        f"unreadable ({raw_probe['status']}); another commit is stale ({stale['status']}); two "
        f"files are failed ({two['status']})",
        gap_probe["status"] == "incomplete"
        and raw_probe["status"] == "unreadable"
        and stale["status"] == "stale"
        and two["status"] == "failed",
    )
    # Evidence named for the probe that cannot be read is that probe's, unreadable: never
    # traded for the not_run reason (a bad digest with or without a usable probe_id).
    for label, edit in (
        ("a bad body digest", lambda b: b.__setitem__("body_sha256", "0" * 64)),
        (
            "a bad body digest and no probe_id",
            lambda b: (b.__setitem__("body_sha256", "0" * 64), b.pop("probe_id")),
        ),
        (
            "a bad body digest and a probe_id that is not a string",
            lambda b: (b.__setitem__("body_sha256", "0" * 64), b.__setitem__("probe_id", 7)),
        ),
    ):
        broken = tmp / ("unreadable-" + re.sub(r"\W+", "-", label))
        shutil.copytree(ev, broken)
        body = json.loads((broken / path.name).read_bytes())
        edit(body)
        (broken / path.name).write_text(json.dumps(body), encoding="utf-8")
        with _enforced(doc, tmp):
            probe = _probe(broken)
        check(
            cid,
            f"{label}: the probe reads unreadable, not not_run ({probe['status']})",
            probe["status"] == "unreadable",
        )
    # A file that names no known probe is nobody's evidence: listed as unexpected, and the
    # boundary probe keeps its not_run reason (it is not attributed to it).
    stray = tmp / "stray"
    stray.mkdir()
    stray_body = json.loads(path.read_bytes())
    stray_body["body_sha256"] = "0" * 64
    stray_body.pop("probe_id")
    (stray / "some_other_thing.evidence.json").write_text(json.dumps(stray_body), encoding="utf-8")
    with _enforced(doc, tmp):
        stray_report = zeq.build_qualification_report(stray, zeq.current_target(ROOT), root=ROOT)
    stray_row = next(p for p in stray_report["probes"] if p["probe_id"] == PROBE)
    check(
        cid,
        "an unreadable file named for no known probe is only unexpected evidence "
        f"({stray_row['status']}, {stray_report['unexpected_evidence']})",
        stray_row["status"] == "not_run"
        and [e["probe_id"] for e in stray_report["unexpected_evidence"]] == [None]
        and stray_report["verdict"] == "not_qualified",
    )
    shouted = tmp / "shouted"
    shouted.mkdir()
    (shouted / f"{PROBE.upper()}.evidence.json").write_text(
        json.dumps(stray_body), encoding="utf-8"
    )
    with _enforced(doc, tmp):
        shouted_report = zeq.build_qualification_report(
            shouted, zeq.current_target(ROOT), root=ROOT
        )
    shouted_row = next(p for p in shouted_report["probes"] if p["probe_id"] == PROBE)
    check(
        cid,
        "an unreadable file named for the probe in another case is not its evidence "
        f"({shouted_row['status']}, {shouted_report['unexpected_evidence']})",
        shouted_row["status"] == "not_run"
        and [e["probe_id"] for e in shouted_report["unexpected_evidence"]] == [None],
    )
    (tmp / "garbage").mkdir()
    (tmp / "garbage" / path.name).write_text("{not json", encoding="utf-8")
    with _enforced(doc, tmp):
        probe = _probe(tmp / "garbage")
    check(cid, f"a corrupt file: unreadable ({probe['status']})", probe["status"] == "unreadable")
    # No evidence: the two not_run reasons stay (FTF-H027-P4b), never missing, never passed.
    none = tmp / "none"
    none.mkdir()
    with _enforced(None, tmp):
        unset = _probe(none)
    with _enforced(doc, tmp):
        configured = _probe(none)
    check(
        cid,
        f"no evidence: not_run with its reason, unset and configured ({unset['reasons']}, "
        f"{configured['reasons']})",
        unset["status"] == "not_run"
        and unset["reasons"] == ["private boundary not enforced: SOVRA_PRIVATE_BOUNDARY is unset"]
        and configured["status"] == "not_run"
        and configured["reasons"]
        == [
            "private boundary configured (SOVRA_PRIVATE_BOUNDARY set); per-deployment "
            "routed-against-refused evidence is FTF-H027-P3 work and is not collected here"
        ],
    )
    with _enforced(doc, tmp):
        checks = [
            {"check_id": c[0], "observed": "not_run", "reason": "r"}
            for c in zeq.PROBES[PROBE].required_checks
        ]
        out = _outcome(
            lambda: zeq.write_probe_evidence(
                tmp / "w",
                PROBE,
                checks[:-1],
                {"boundary-manifest": b"m"},
                hashlib.sha256(b"m").hexdigest(),
            )
        )
        ok = _outcome(
            lambda: zeq.write_probe_evidence(
                tmp / "w",
                PROBE,
                checks,
                {"boundary-manifest": b"m"},
                hashlib.sha256(b"m").hexdigest(),
            )
        )
        not_collectible = _outcome(
            lambda: zeq.write_probe_evidence(tmp / "w2", "gpu_worker_egress", [], {}, "0" * 64)
        )
    check(
        cid,
        f"the writer takes exactly the required checks ({out!r}, {ok!r}, {not_collectible!r})",
        type(out) is zeq.InvalidEvidenceError
        and isinstance(ok, Path)
        and type(not_collectible) is zeq.InvalidEvidenceError,
    )


def test_event(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-EVENT"
    records: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(f"{record.levelname} {record.getMessage()}")

    handler = _Capture()
    pb._REFUSAL_LOGGER.addHandler(handler)
    try:
        secret_path = tmp / "manifest-CANARY-path.yaml"
        with _enforced(None, tmp):
            os.environ[pb.BOUNDARY_ENV_VAR] = str(secret_path)
            before = len(pb.refusal_events())
            first = _outcome(pb.runtime_private_boundary)
            second = _outcome(pb.runtime_private_boundary)
            events = pb.refusal_events()[before:]
            check(
                cid,
                f"a manifest that does not load: each refusing call raises and records one event "
                f"({first!r}, {events})",
                type(first) is pb.InvalidBoundaryManifestError
                and type(second) is pb.InvalidBoundaryManifestError
                and events == (("unknown", "boundary_manifest_invalid"),) * 2
                and "boundary" not in pb._RUNTIME,
            )
            check(
                cid,
                f"the event is content-free: the code only ({records})",
                records == ["ERROR boundary_manifest_invalid"] * 2
                and "CANARY" not in "".join(records),
            )
            secret_path.write_text("surfaces: [CANARY-text", encoding="utf-8")
            before = len(pb.refusal_events())
            invalid = _outcome(pb.runtime_private_boundary)
            check(
                cid,
                "an invalid manifest is the same event, with none of its text",
                type(invalid) is pb.InvalidBoundaryManifestError
                and pb.refusal_events()[before:] == (("unknown", "boundary_manifest_invalid"),)
                and "CANARY" not in "".join(records),
            )
            os.environ[pb.BOUNDARY_ENV_VAR] = ""
            before = len(pb.refusal_events())
            empty = _outcome(pb.runtime_private_boundary)
            check(
                cid,
                "set but empty fails closed with the event too",
                type(empty) is pb.InvalidBoundaryManifestError
                and len(pb.refusal_events()) == before + 1,
            )
        with _enforced(_document(), tmp):
            before = len(pb.refusal_events())
            loaded = _outcome(pb.runtime_private_boundary)
            again = _outcome(pb.runtime_private_boundary)
            check(
                cid,
                "a manifest that loads records nothing and is cached",
                isinstance(loaded, pb.PrivateBoundary)
                and again is loaded
                and len(pb.refusal_events()) == before,
            )
        with _enforced(None, tmp):
            before = len(pb.refusal_events())
            check(
                cid,
                "unset: None, cached, no event",
                pb.runtime_private_boundary() is None
                and pb._RUNTIME == {"boundary": None}
                and len(pb.refusal_events()) == before,
            )
    finally:
        pb._REFUSAL_LOGGER.removeHandler(handler)


def test_origin() -> None:
    cid = "FTF-H027-P3C2-ORIGIN"
    u = bo.origin_endpoint_url
    for origin, want in (
        ("https://ui.corp.internal", "https://ui.corp.internal:443/"),
        ("http://ui.corp.internal", "http://ui.corp.internal:80/"),
        ("https://ui.corp.internal:8443", "https://ui.corp.internal:8443/"),
        ("http://127.0.0.1:3000", "http://127.0.0.1:3000/"),
        ("http://[fd00::5]:3000", "http://[fd00::5]:3000/"),
        ("https://ui.corp.internal:80", "https://ui.corp.internal:80/"),
    ):
        check(cid, f"canonical {origin!r} -> {want!r} ({u(origin)!r})", u(origin) == want)
    for bad in (
        "https://ui.corp.internal:443",
        "http://ui.corp.internal:80",
        "HTTPS://ui.corp.internal",
        "Https://ui.corp.internal",
        "https://ui.corp.internal:08443",
        "https://ui.corp.internal:+8443",
        "https://ui.corp.internal:",
        "https://ui.corp.internal#",
        "https://ui.corp.internal?",
        "https://ui.corp.internal/",
        " https://ui.corp.internal",
        "https://ui.corp.internal ",
        "https://ui.corp.\tinternal",
        "https://ui.corp.internal\n",
        "https://ui.corp.internal:\uff18\uff14\uff14\uff13",
        "https://user@ui.corp.internal",
    ):
        check(cid, f"non-canonical {bad!r} is not an origin ({u(bad)!r})", u(bad) is None)


def test_chart() -> None:
    cid = "FTF-H027-P3C2-CHART"
    helm = HELM_BOUNDARY.read_text(encoding="utf-8")
    block = helm[helm.index("$origin := .Values.provided.browserOrigin") : helm.index("telemetry:")]
    check(
        cid,
        "the chart fails the render when the declared browser origin is not the public web origin",
        "{{- if ne $written (.Values.settings.publicWebOrigin | toString) }}" in block
        and '{{- fail (printf "provided.browserOrigin must be settings.publicWebOrigin' in block
        and '(and (eq $origin.scheme "https") (eq (int $origin.port) 443))' in block
        and '(and (eq $origin.scheme "http") (eq (int $origin.port) 80))' in block
        and 'ternary (printf "%s://%s" $origin.scheme $origin.host)' in block
        and block.index("fail (printf") < block.index("browser:\n"),
    )
    production = PRODUCTION.read_text(encoding="utf-8")
    refusals = production.split("RENDER_REFUSALS: list", 1)[1].split("\n]\n", 1)[0]
    check(
        cid,
        "the chart's proof renders each mismatch and expects the refusal (CI: Helm)",
        refusals.count('"provided.browserOrigin must be settings.publicWebOrigin"') == 4
        and '"provided.browserOrigin.port=8443"' in refusals
        and '"provided.browserOrigin.host=other.sovra.invalid"' in refusals
        and '"provided.browserOrigin.scheme=http"' in refusals
        and '"settings.publicWebOrigin=https://factory.sovra.invalid:443"' in refusals,
    )


def test_cli(tmp: Path) -> None:
    cid = "FTF-H027-P3C2-CLI"

    def run(argv: list[str]) -> tuple[Any, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = _outcome(lambda: pbe.main(argv))
        return code, out.getvalue(), err.getvalue()

    with _enforced(None, tmp):
        code, out, err = run(["--out", str(tmp / "cli-unset")])
    check(
        cid,
        f"unset: exit 2, nothing written ({code}, {err!r})",
        code == 2
        and out == ""
        and "SOVRA_PRIVATE_BOUNDARY is unset" in err
        and not (tmp / "cli-unset").exists(),
    )
    with _enforced(None, tmp):
        os.environ[pb.BOUNDARY_ENV_VAR] = str(tmp / "CANARY-missing.yaml")
        code, out, err = run(["--out", str(tmp / "cli-bad")])
    check(
        cid,
        f"a manifest that does not load: exit 1, content-free ({code}, {err!r})",
        code == 1 and out == "" and "CANARY" not in err and "InvalidBoundaryManifestError" in err,
    )
    with _enforced(_document(), tmp), _patched(pbe, "_lookup", _no_dns):
        code, out, err = run(["--out", str(tmp / "cli-ok")])
        written = tmp / "cli-ok" / f"{PROBE}.evidence.json"
    check(
        cid,
        f"enforced: exit 0 and the evidence path on stdout ({code}, {out!r})",
        code == 0 and json.loads(out) == {"evidence": str(written)} and written.is_file(),
    )
    shared = (ROOT / "tests" / "integration" / "boundary_evidence_probe.py").read_text(
        encoding="utf-8"
    )
    check(
        cid,
        "the live probe runs the collector's own main and reads the evidence it wrote",
        'pbe.main(["--out", str(out)])' in shared
        and '"private_boundary_enforced.evidence.json"' in shared,
    )
    for path, what in ((PLACEMENT, "compact placement"), (PRODUCTION, "chart")):
        text = path.read_text(encoding="utf-8")
        check(
            cid,
            f"the {what}'s live run collects with the shared probe and pins its DNS result",
            "boundary_evidence_probe.EVIDENCE_SCRIPT" in text
            and "boundary_evidence_probe.problems(" in text
            and re.search(r'^EVIDENCE_DNS_FORWARDING = "(no_answer|answered)"$', text, re.M)
            is not None,
        )
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "boundary_evidence_probe", ROOT / "tests" / "integration" / "boundary_evidence_probe.py"
    )
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    good: dict[str, Any] = {
        "exit": 0,
        "subject": {"boundary_id": "b", "boundary_digest": "d"},
        "boundary": {"boundary_id": "b", "boundary_digest": "d"},
        "declared": {s: (2 if s == "data" else 0) for s in SURFACES},
        "observed": {
            "manifest_bound": "bound",
            "dns_forwarding_closed": "answered",
            "blocked_egress_counted": "counted",
        },
        "record": "a" * 40,
        "commit": "a" * 40,
        "probe": {"status": "failed", "reasons": ["dns_forwarding_closed: failed"]},
        "raw": {"data_routed": json.dumps({"results": {"db": "reached", "store": "reached"}})},
    }
    head = "a" * 40
    for s in SURFACES:
        good["observed"][f"{s}_refused"] = "refused_no_connection"
        good["observed"][f"{s}_routed"] = "2/2" if s == "data" else "none_declared"
    line = "noise\nEVIDENCE=" + json.dumps(good) + "\n"
    check(
        cid,
        "the live judge accepts exactly the pinned result",
        probe.parse(line) == good
        and probe.problems(good, "answered", head) == []
        and tuple(probe.SURFACES) == tuple(SURFACES),
    )
    for label, edit, dns in (
        ("another DNS result than pinned", lambda g: None, "no_answer"),
        (
            "a surface not refused",
            lambda g: g["observed"].__setitem__("judge_refused", "not_refused"),
            "answered",
        ),
        (
            "a declared destination not reached",
            lambda g: g["observed"].__setitem__("data_routed", "1/2"),
            "answered",
        ),
        (
            "none_declared where something is declared",
            lambda g: g["observed"].__setitem__("data_routed", "none_declared"),
            "answered",
        ),
        ("a missing check", lambda g: g["observed"].pop("review_routed"), "answered"),
        (
            "an unbound subject",
            lambda g: g.__setitem__("subject", {"boundary_id": "b", "boundary_digest": "x"}),
            "answered",
        ),
        ("no subject", lambda g: g.__setitem__("subject", {}), "answered"),
        ("a collector that failed", lambda g: g.__setitem__("exit", 1), "answered"),
        (
            "a record that is not the checkout's commit",
            lambda g: g.__setitem__("record", "f" * 40),
            "answered",
        ),
        (
            "evidence from another commit",
            lambda g: g.__setitem__("commit", "f" * 40),
            "answered",
        ),
        (
            "a probe row read passed with the resolver open",
            lambda g: g.__setitem__("probe", {"status": "passed", "reasons": []}),
            "answered",
        ),
        (
            "a manifest that changed",
            lambda g: g["observed"].__setitem__("manifest_bound", "manifest_changed_since_start"),
            "answered",
        ),
    ):
        bad = copy.deepcopy(good)
        edit(bad)
        check(cid, f"the live judge reports {label}", probe.problems(bad, dns, head) != [])
    # A declared destination not reached is pinned by destination and cause class, exactly.
    lost = copy.deepcopy(good)
    lost["observed"]["data_routed"] = "1/2"
    lost["raw"]["data_routed"] = json.dumps(
        {"results": {"db": "reached", "store": "unreachable:tls_untrusted"}}
    )
    lost["probe"] = {
        "status": "failed",
        "reasons": ["data_routed: failed", "dns_forwarding_closed: failed"],
    }
    pin = {"data_routed": {"store": "unreachable:tls_untrusted"}}
    check(
        cid,
        "the live judge accepts an unreached destination pinned with its cause "
        f"({probe.problems(lost, 'answered', head, pin)})",
        probe.problems(lost, "answered", head, pin) == [],
    )
    for label, got_evidence, pinned in (
        ("an unreached destination that is not pinned", lost, None),
        ("another cause than pinned", lost, {"data_routed": {"store": "unreachable:timed_out"}}),
        (
            "another destination than pinned, with the same cause",
            lost,
            {"data_routed": {"db": "unreachable:tls_untrusted"}},
        ),
        ("a pin without a cause class", lost, {"data_routed": {"store": "unreachable:"}}),
        ("a pin that is not an unreached outcome", lost, {"data_routed": {"store": "reached"}}),
        ("a pinned destination that was reached", good, pin),
        ("a pin on a check that is not a routed check", lost, {"data_refused": {"store": "x"}}),
        ("an empty pin", lost, {"data_routed": {}}),
        (
            "more pins than declared destinations",
            lost,
            {"data_routed": dict.fromkeys("abc", "unreachable:tls_untrusted")},
        ),
        (
            "a pin on a surface that declares nothing",
            lost,
            {**pin, "judge_routed": {"j": "unreachable:timed_out"}},
        ),
    ):
        check(
            cid,
            f"the live judge reports {label}",
            probe.problems(got_evidence, "answered", head, pinned) != [],
        )
    # A pin names one of the collector's cause classes: an outcome that is not an unreached one,
    # an unclassified failure or free text cannot be pinned even when the evidence says the same.
    for outcome in ("refused", "unreachable", "unreachable:unclassified", "unreachable:by design"):
        same = copy.deepcopy(lost)
        same["raw"]["data_routed"] = json.dumps({"results": {"db": "reached", "store": outcome}})
        check(
            cid,
            f"the live judge refuses a pin of {outcome!r} that the evidence matches",
            probe.problems(same, "answered", head, {"data_routed": {"store": outcome}}) != [],
        )
    check(
        cid,
        "the judge's cause classes are the collector's, without `unclassified`",
        list(probe.CAUSE_CLASSES) == list(dict.fromkeys(name for _k, name in pbe._CAUSES)),
    )
    for label, raw_value in (
        ("no per-destination results", None),
        ("results that are not the declared count", json.dumps({"results": {"db": "reached"}})),
        ("unreadable results", "{"),
    ):
        bare = copy.deepcopy(good)
        if raw_value is None:
            bare["raw"].pop("data_routed")
        else:
            bare["raw"]["data_routed"] = raw_value
        check(
            cid,
            f"the live judge reports {label}",
            probe.problems(bare, "answered", head) != [],
        )
    closed = copy.deepcopy(good)
    closed["observed"]["dns_forwarding_closed"] = "no_answer"
    closed["probe"] = {"status": "passed", "reasons": []}
    check(
        cid,
        "with the resolver closed the pinned probe row is passed, and failed is reported",
        probe.problems(closed, "no_answer", head) == []
        and probe.problems({**closed, "probe": good["probe"]}, "no_answer", head) != []
        and probe.problems(good, "answered", "b" * 40) != [],
    )
    check(
        cid,
        "no evidence line is a failure",
        probe.problems(probe.parse("nothing"), "answered", head) != [],
    )


def test_commit_record(tmp: Path) -> None:
    """In an image there is no git metadata: the commit is the image's own build record,
    exactly 40 lowercase hex characters, or nothing is written."""
    cid = "FTF-H027-P3C2-COMMIT"
    good = "0123456789abcdef0123456789abcdef01234567"
    root = tmp / "image-root"
    root.mkdir()
    record = root / "BUILD_COMMIT"

    def no_git(*_a: object, **_k: object) -> Any:
        raise FileNotFoundError("git")

    class _Git:
        def __init__(self, head: str) -> None:
            self.stdout = head + "\n"

    with _patched(zeq.subprocess, "run", no_git):
        missing = _outcome(lambda: zeq._git_head(root))
        record.write_bytes(good.encode())
        check(
            cid,
            f"no git metadata: the image's record is the commit; none at all is a refusal "
            f"({missing!r})",
            zeq._git_head(root) == good
            and type(missing) is zeq.ZeroEgressReportError
            and zeq.current_target(root).commit == good,
        )
        for label, content in (
            ("empty", b""),
            ("the Dockerfile's placeholder", b"unrecorded"),
            ("the all-zero placeholder", b"0" * 40),
            ("a trailing newline", good.encode() + b"\n"),
            ("upper case", good.upper().encode()),
            ("39 characters", good[:39].encode()),
            ("41 characters", good.encode() + b"0"),
            ("a short id", b"0123456"),
            ("not ASCII", "\u0660".encode() * 40),
            ("a space inside", (good[:20] + " " + good[21:]).encode()),
        ):
            record.write_bytes(content)
            out = _outcome(lambda: zeq._git_head(root))
            check(
                cid,
                f"a record that is {label} is a typed refusal ({out!r})",
                type(out) is zeq.BuildCommitRecordError
                and out.code == "zero_egress_build_commit_invalid"
                and good[:8] not in str(out),
            )
        # Git metadata that cannot name a commit (a corrupt or unborn repository, a refused
        # directory): a refusal, the record is never used unchecked.
        record.write_bytes(good.encode())
        for marker, make in (
            ("a .git directory", lambda p: p.mkdir()),
            ("a .git file (a worktree)", lambda p: p.write_text("gitdir: elsewhere")),
        ):
            make(root / ".git")
            out = _outcome(lambda: zeq._git_head(root))
            check(
                cid,
                f"{marker} whose git fails, with a well-formed record: a refusal ({out!r})",
                type(out) is zeq.ZeroEgressReportError,
            )
            if (root / ".git").is_dir():
                (root / ".git").rmdir()
            else:
                (root / ".git").unlink()
        check(cid, "with the marker gone the record is read again", zeq._git_head(root) == good)
        record.unlink()
        record.mkdir()
        out = _outcome(lambda: zeq._git_head(root))
        check(
            cid,
            f"a record that cannot be read is a refusal ({out!r})",
            type(out) is zeq.BuildCommitRecordError,
        )
        record.rmdir()
    other = "f" * 40
    with _patched(zeq.subprocess, "run", lambda *_a, **_k: _Git(good)):
        check(cid, "git metadata and no record: git's commit", zeq._git_head(root) == good)
        record.write_bytes(good.encode())
        check(cid, "git metadata and an equal record: git's commit", zeq._git_head(root) == good)
        record.write_bytes(other.encode())
        out = _outcome(lambda: zeq._git_head(root))
        check(
            cid,
            f"a record that disagrees with the checkout is a refusal, git never overridden "
            f"({out!r})",
            type(out) is zeq.BuildCommitRecordError,
        )
        record.write_bytes(b"unrecorded")
        out = _outcome(lambda: zeq._git_head(root))
        check(
            cid,
            "a malformed record is a refusal even with git metadata",
            type(out) is zeq.BuildCommitRecordError,
        )

    # The collector writes nothing when the commit cannot be established.
    def refuse(_root: Path = ROOT) -> str:
        raise zeq.BuildCommitRecordError("the build commit record is not a commit id")

    out_dir = tmp / "no-commit"
    err = io.StringIO()
    with (
        _enforced(_document(), tmp),
        _patched(pbe, "_lookup", _no_dns),
        _patched(zeq, "_git_head", refuse),
        contextlib.redirect_stderr(err),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        code = pbe.main(["--out", str(out_dir)])
    check(
        cid,
        f"no usable commit: the collector exits 1, typed, and writes no evidence ({code}, "
        f"{err.getvalue()!r})",
        code == 1
        and "BuildCommitRecordError" in err.getvalue()
        and not list(out_dir.glob("*.evidence.json")),
    )
    docker = (ROOT / "infra" / "internal" / "factory" / "Dockerfile").read_text(encoding="utf-8")
    check(
        cid,
        "the Factory image writes the record from its build argument, at the fixed path",
        "ARG SOVRA_BUILD_COMMIT=unrecorded\n"
        "RUN printf '%s' \"$SOVRA_BUILD_COMMIT\" > /srv/sovra/BUILD_COMMIT\n"
        in docker
        and zeq.BUILD_COMMIT_FILE == "BUILD_COMMIT"
        and not (ROOT / "BUILD_COMMIT").exists(),
    )
    # The argument is passed on the build command only. The compose file declares none, so no
    # silent default can appear there: an image built without it holds the refused placeholder.
    compose_text = (ROOT / "infra" / "internal" / "compose.yaml").read_text(encoding="utf-8")
    runbook = (ROOT / "infra" / "internal" / "README.md").read_text(encoding="utf-8")
    check(
        cid,
        "the compose file declares no build-commit argument; the runbook gives the build command",
        "SOVRA_BUILD_COMMIT" not in compose_text
        and "BUILD_COMMIT" not in compose_text
        and 'docker compose build --build-arg SOVRA_BUILD_COMMIT="$(git rev-parse HEAD)"' in runbook
        and "it is not a signature" in runbook,
    )
    for path in (PLACEMENT, PRODUCTION):
        text = path.read_text(encoding="utf-8")
        check(
            cid,
            f"{path.name}: the Factory image is built with the checkout's commit and a build "
            "with another value is shown caught",
            '"--build-arg", f"SOVRA_BUILD_COMMIT={boundary_evidence_probe.head_commit(ROOT)}"'
            in text
            and "boundary_evidence_probe.OTHER_COMMIT" in text,
        )


def test_exact_values(tmp: Path) -> None:
    """Small exact behaviours the mutation gate asks for: every comparison in the collector and
    in the binding is on the value as written (no case- or space-tolerant match), and every
    guard is observed."""
    import dataclasses
    import time
    import types

    cid = "FTF-H027-P3C2-EXACT"
    policy = pbe._policy()
    check(
        cid,
        "the collector's caller policy is named and admits every private range and port",
        policy.name == "private-boundary-evidence"
        and policy.allowed_schemes == frozenset({"http", "https"})
        and policy.allowed_ports == frozenset(range(1, 65536))
        and len(policy.explicit_private_allowlist) == 5,
    )
    full = _outcome(lambda: pbe._Listener({("127.0.0.1", p) for p in range(1, 65536)}))
    check(
        cid,
        f"no undeclared loopback port is that refusal, by name ({full!r})",
        type(full) is OSError and str(full) == "no undeclared loopback port",
    )
    listener = pbe._Listener(set())
    try:
        started = time.monotonic()
        settled = listener.settle(listener.count, 300)
        check(
            cid,
            "settle returns at once when the count is already reached",
            settled == listener.count and time.monotonic() - started < 1.0,
        )
    finally:
        listener.close()
    closed: list[str] = []
    pbe._closing(types.SimpleNamespace(close=lambda: closed.append("closed")))
    pbe._closing(object())
    check(cid, "a response that can be closed is closed", closed == ["closed"])
    for bad in (" Guarded_Fetch_In_Boundary ", "GUARDED_FETCH_IN_BOUNDARY", "no_such_function"):
        with _patched(pbe, "BOUNDARY_ENTRY_FUNCTIONS", {"x": bad}):
            out = _outcome(lambda: pbe._entry("x"))
        check(
            cid, f"an entry function spelled {bad!r} is no entry ({out!r})", type(out) is KeyError
        )
    for function in sorted(set(pbe.BOUNDARY_ENTRY_FUNCTIONS.values())):
        for bad in (f" {function} ", function.upper()):
            with _patched(pbe, "BOUNDARY_ENTRY_FUNCTIONS", {"x": bad}):
                out = _outcome(lambda: pbe._entry("x"))
                types_for = pbe._refusal_types("x")
            check(
                cid,
                f"an entry function spelled {bad!r} is no entry and has only the boundary's "
                f"own refusals ({out!r})",
                type(out) is KeyError and types_for == pb.BOUNDARY_REFUSALS,
            )
    check(
        cid,
        "each kind of boundary function has exactly its own typed refusal",
        pbe._refusal_types("browser") == (pbe.BrowserOriginNotPermittedError,)
        and pbe._refusal_types("gateway") == (pbe.OutboundPolicyError,)
        and pbe._refusal_types("review") == (pbe.OutboundPolicyError,)
        and pbe._refusal_types("data") == pb.BOUNDARY_REFUSALS,
    )
    quiet: Any = types.SimpleNamespace(count=0, port=9, settle=lambda *_a: 0)
    for spelled in (" refused ", "REFUSED"):
        with (
            _patched(pbe, "_dial", lambda *_a, s=spelled: s),
            _patched(pbe, "_control", lambda _l: True),
        ):
            dialled_result = pbe._refused_check("gateway", quiet)[0]
            ingress_result = pbe._browser_refused_check(quiet)[0]
        check(
            cid,
            f"an outcome spelled {spelled!r} is not a refusal ({dialled_result}, {ingress_result})",
            dialled_result == "not_refused" and ingress_result == "not_refused",
        )
    shut = pbe._Listener(set())
    shut.close()
    check(
        cid,
        "a closed listener has stopped its thread and released its socket",
        shut._stop.is_set() and not shut._thread.is_alive() and shut._sock.fileno() == -1,
    )
    with _enforced(_document(), tmp) as manifest:
        loaded = pb.load_private_boundary(manifest)
        with _patched(pb, "runtime_private_boundary", lambda: None):
            env_only = _outcome(lambda: pbe.collect(tmp / "half-a"))
        os.environ.pop(pb.BOUNDARY_ENV_VAR)
        with _patched(pb, "runtime_private_boundary", lambda: loaded):
            boundary_only = _outcome(lambda: pbe.collect(tmp / "half-b"))
    check(
        cid,
        f"a manifest path without a boundary, or a boundary without its path, is no enforced "
        f"boundary ({env_only!r}, {boundary_only!r})",
        type(env_only) is pb.InvalidBoundaryRequestError
        and type(boundary_only) is pb.InvalidBoundaryRequestError,
    )
    with _enforced(None, tmp):
        pb._RUNTIME["boundary"] = None
        out = _outcome(pbe._runtime)
        check(
            cid,
            f"no boundary: the collector's runtime lookup refuses ({out!r})",
            type(out) is pb.InvalidBoundaryRequestError,
        )
    with _enforced(_document(gateway=[_ep("gw", SERVICE)]), tmp):
        paths: list[str] = []

        def tcp(*args: Any) -> Any:
            paths.append(f"tcp:{args[2]}")
            raise pb.DestinationOutsideBoundaryError("spy")

        def http(surface: str) -> Any:
            paths.append("http")
            raise KeyError(surface)

        with _patched(pb, "connect_in_boundary", tcp), _patched(pbe, "_entry", http):
            for scheme in ("http", "https", "HTTP", " http ", "tcp"):
                _outcome(partial(pbe._dial, "gateway", scheme, "127.0.0.1", SERVICE))
        check(
            cid,
            f"only `http` and `https` exactly take the HTTP function; any other spelling is "
            f"dialled as TCP under its own name ({paths})",
            paths == ["http", "http", "tcp:HTTP", "tcp: http ", "tcp:tcp"],
        )
        paths.clear()
        origin_calls: list[str] = []
        with (
            _patched(pb, "connect_in_boundary", tcp),
            _patched(pbe, "_entry", http),
            _patched(
                pbe, "require_browser_origin_in_boundary", lambda *a: origin_calls.append(a[0])
            ),
        ):
            for spelled in ("BROWSER", " browser ", "HISTORY", " history "):
                _outcome(partial(pbe._dial, spelled, "http", "127.0.0.1", SERVICE))
            _outcome(partial(pbe._dial, "browser", "http", "127.0.0.1", SERVICE))
            _outcome(partial(pbe._dial, "history", "http", "127.0.0.1", SERVICE))
        check(
            cid,
            f"only `browser` and `history` exactly leave the HTTP function ({paths}, "
            f"{origin_calls})",
            paths == ["http"] * 4 + ["tcp:http"]
            and origin_calls == [f"http://127.0.0.1:{SERVICE}"],
        )

        class _Silent:
            count = 0
            _sock = types.SimpleNamespace(getsockname=lambda: ("127.0.0.1", SERVICE))

            @staticmethod
            def settle(_want: int) -> int:
                return 0

        silent: Any = _Silent()
        check(
            cid,
            "a control dial the listener never counted is not a control",
            pbe._control(silent) is False,
        )
        check(
            cid,
            "a TCP dial refused by the boundary on a guarded surface is `refused`",
            pbe._dial("gateway", "tcp", "127.0.0.1", _dead_port()) == "refused",
        )
        check(
            cid,
            "an undeclared default-port origin is refused by the start check",
            pbe._dial_browser_default("https", "nowhere.internal") == "refused",
        )
    dialled: list[Any] = []

    class _Padded:
        count = 0

        class _sock:  # noqa: N801 -- stands in for the listener's socket attribute
            @staticmethod
            def getsockname() -> tuple[str, int]:
                return (" 127.0.0.1 ", 9)

        @staticmethod
        def settle(_want: int) -> int:
            return 1

    def record(address: Any, **_k: object) -> Any:
        dialled.append(address)
        raise OSError("not dialled in this test")

    padded: Any = _Padded()
    with _patched(pbe.socket, "create_connection", record):
        reached = pbe._control(padded)
    check(
        cid,
        "a listener address that only resembles loopback is never dialled",
        reached is False and dialled == [],
    )
    # The surface names are compared as written.
    seen: list[tuple[str, str]] = []

    def spy_dial(surface: str, scheme: str, host: str, port: int) -> str:
        seen.append((surface, scheme))
        return "refused"

    fake_listener: Any = types.SimpleNamespace(count=0, port=9, settle=lambda *_a: 0)
    with _patched(pbe, "_dial", spy_dial), _patched(pbe, "_control", lambda _l: True):
        pbe._refused_check("history", fake_listener)
        pbe._refused_check("HISTORY", fake_listener)
        pbe._refused_check(" history ", fake_listener)
    check(
        cid,
        f"only `history` exactly is dialled as TCP ({seen})",
        seen == [("history", "tcp"), ("HISTORY", "http"), (" history ", "http")],
    )
    endpoint = types.SimpleNamespace(name="web", scheme="https", host="ui.internal", port=443)
    fake_boundary: Any = types.SimpleNamespace(
        surfaces={"BROWSER": (endpoint,), "gateway": (endpoint,)}
    )
    seen.clear()
    with (
        _patched(pbe, "_dial", spy_dial),
        _patched(pbe, "_dial_browser_default", lambda *_a: "reached"),
    ):
        upper = pbe._routed_check("BROWSER", fake_boundary)
    with _patched(pbe, "_dial", lambda *_a: " Reached "):
        padded_outcome = pbe._routed_check("gateway", fake_boundary)
    with _patched(pbe, "_dial", lambda *_a: "REACHED"):
        upper_outcome = pbe._routed_check("gateway", fake_boundary)
    check(
        cid,
        f"only `browser` exactly takes the origin path, and only `reached` exactly counts "
        f"({upper}, {padded_outcome}, {upper_outcome})",
        seen == [("BROWSER", "https")]
        and upper[0] == "0/1"
        and padded_outcome[0] == "0/1"
        and upper_outcome[0] == "0/1",
    )
    # collect(): only `browser` exactly takes the ingress check; `not_run` exactly has no raw file.
    calls: list[str] = []

    def dialled_check(surface: str, _listener: Any) -> tuple[str, dict[str, Any]]:
        calls.append(f"dial:{surface}")
        return "x", {}

    def ingress_check(_listener: Any) -> tuple[str, dict[str, Any]]:
        calls.append("ingress")
        return "x", {}

    with (
        _enforced(_document(), tmp),
        _patched(pbe, "BOUNDARY_EVIDENCE_SURFACES", ("BROWSER",)),
        _patched(pbe, "_refused_check", dialled_check),
        _patched(pbe, "_browser_refused_check", ingress_check),
        _patched(pbe, "_routed_check", lambda s, _b: ("none_declared", {})),
        _patched(pbe, "_dns_check", lambda _h: ("no_answer", {})),
        _patched(pbe, "write_probe_evidence", lambda *a, **k: tmp / "unused"),
    ):
        pbe.collect(tmp / "exact-surface")
    check(
        cid,
        f"a surface named BROWSER is dialled, not treated as ingress ({calls})",
        calls == ["dial:BROWSER"],
    )
    with (
        _enforced(_document(), tmp),
        _patched(pbe, "_dns_check", lambda _h: ("NOT_RUN", {"reason": "spelled another way"})),
    ):
        written = _outcome(lambda: pbe.collect(tmp / "exact-not-run"))
        body = json.loads(written.read_bytes()) if isinstance(written, Path) else {}
    dns: dict[str, Any] = next(
        (c for c in body.get("checks", []) if c["check_id"] == "dns_forwarding_closed"), {}
    )
    check(
        cid,
        f"only `not_run` exactly is a check without raw evidence ({written!r}, {dns})",
        dns.get("observed") == "NOT_RUN" and "ref" in dns and "reason" not in dns,
    )
    # manifest_bound: ids and digests are compared exactly, on both sides.
    with _enforced(_document(), tmp) as manifest:
        real = pb.load_private_boundary(manifest)
        for label, runtime, reloaded, want in (
            ("identical", real, real, "bound"),
            (
                "a reloaded digest in another case",
                real,
                dataclasses.replace(real, digest=real.digest.upper()),
                "manifest_changed_since_start",
            ),
            (
                "a reloaded id in another case",
                real,
                dataclasses.replace(real, boundary_id=real.boundary_id.upper()),
                "manifest_changed_since_start",
            ),
        ):
            pb._RUNTIME["boundary"] = runtime
            with (
                _patched(pb, "load_private_boundary", lambda _p, reloaded=reloaded: reloaded),
                _patched(pbe, "_lookup", _no_dns),
            ):
                got = _observed(pbe.collect(tmp / ("bound-exact-" + re.sub(r"\W+", "-", label))))
            check(
                cid,
                f"manifest_bound, {label}: {want} ({got['manifest_bound']})",
                got["manifest_bound"] == want,
            )
        pb._RUNTIME.clear()
        # The report's binding: the builder's manifest is compared exactly too.
        subject = {"boundary_id": real.boundary_id, "boundary_digest": real.digest}
        for label, built, bound in (
            ("identical", real, True),
            (
                "an id in another case",
                dataclasses.replace(real, boundary_id=real.boundary_id.upper()),
                False,
            ),
            (
                "an id with spaces",
                dataclasses.replace(real, boundary_id=f" {real.boundary_id} "),
                False,
            ),
            (
                "a digest in another case",
                dataclasses.replace(real, digest=real.digest.upper()),
                False,
            ),
            ("a digest with spaces", dataclasses.replace(real, digest=f" {real.digest} "), False),
        ):
            with _patched(pb, "load_private_boundary", lambda _p, built=built: built):
                reasons = zeq._boundary_binding_reasons(subject)
            check(
                cid,
                f"the report's binding, {label}: bound is {bound} ({reasons})",
                (reasons == []) is bound,
            )


def test_cause(tmp: Path) -> None:
    """Why a declared destination was not reached is kept, by class, from the exception chain."""
    import socket
    import ssl
    import urllib.error

    cid = "FTF-H027-P3C2-CAUSE"

    def chained(inner: BaseException, how: str) -> BaseException:
        if how == "reason":
            return urllib.error.URLError(inner)
        try:
            try:
                raise inner
            except BaseException as caught:
                if how == "cause":
                    raise RuntimeError("outer") from caught
                raise pb.BoundaryTransportError("outer") from None
        except BaseException as outer:  # noqa: BLE001 -- the chained exception is the value
            return outer

    classes: list[tuple[BaseException, str]] = [
        (ssl.SSLCertVerificationError("x"), "tls_untrusted"),
        (ssl.SSLError("x"), "tls_other"),
        (ssl.SSLEOFError("x"), "tls_other"),
        (socket.gaierror("x"), "name_not_resolved"),
        (ConnectionRefusedError("x"), "connection_refused"),
        (ConnectionResetError("x"), "connection_reset"),
        (pb.BoundaryDeadlineError("x"), "timed_out"),
        (TimeoutError("x"), "timed_out"),
        (OSError("x"), "unclassified"),
        (ValueError("x"), "unclassified"),
        (pb.BoundaryTransportError("x"), "unclassified"),
    ]
    got = {
        f"{type(exc).__name__}/{how}": pbe._cause(exc if how == "bare" else chained(exc, how))
        for exc, _want in classes
        for how in ("bare", "reason", "cause", "context")
    }
    want = {
        f"{type(exc).__name__}/{how}": name
        for exc, name in classes
        for how in ("bare", "reason", "cause", "context")
    }
    check(
        cid,
        "each failure class is named wherever it sits in the chain (itself, a URLError's reason, "
        f"a cause, a context kept by `from None`); any other failure is unclassified "
        f"({ {k: v for k, v in got.items() if want[k] != v} })",
        got == want,
    )
    check(
        cid,
        "the table is exactly the seven classes, the verification failure before other TLS",
        [name for _k, name in pbe._CAUSES]
        == [
            "tls_untrusted",
            "tls_other",
            "name_not_resolved",
            "connection_refused",
            "connection_reset",
            "timed_out",
            "timed_out",
        ]
        and pbe._CHAIN_LIMIT == 8,
    )
    # A TLS failure wrapped around a refused connection is the TLS class (table order), and a
    # reason that is text is not followed.
    both = chained(chained(ConnectionRefusedError("x"), "cause"), "context")
    both.__context__.__cause__.__context__ = ssl.SSLError("x")  # type: ignore[union-attr]
    worded = urllib.error.URLError("timed out")
    worded.__context__ = socket.gaierror("x")
    check(
        cid,
        "the first class in the table wins over chain order; a textual reason is skipped for "
        "the context",
        pbe._cause(both) == "tls_other" and pbe._cause(worded) == "name_not_resolved",
    )

    # The walk is bounded: a class beyond the eighth link is not seen, the eighth is, and a
    # chain that loops ends.
    def depth(links: int) -> BaseException:
        exc: BaseException = ConnectionRefusedError("x")
        for _ in range(links):
            exc = chained(exc, "cause")
        return exc

    loop = RuntimeError("a")
    loop.__cause__ = RuntimeError("b")
    loop.__cause__.__cause__ = loop
    check(
        cid,
        "the chain walk stops at eight links and at a loop",
        pbe._cause(depth(7)) == "connection_refused"
        and pbe._cause(depth(8)) == "unclassified"
        and pbe._cause(loop) == "unclassified",
    )
    check(
        cid,
        "the outcome carries the class",
        pbe._unreachable(TimeoutError("x")) == "unreachable:timed_out",
    )
    # Live, through the boundary's own functions: a declared name that does not resolve, and
    # (in REFUSED) a declared port nothing listens on.
    lost = "no-such-host.invalid"
    doc = _document(
        gateway=[{**_ep("gw", SERVICE), "host": lost}],
        data=[{**_ep("store", SERVICE), "host": lost}],
        history=[{**_ep("temporal", SERVICE, "tcp"), "host": lost}],
    )
    with _enforced(doc, tmp):
        unresolved = {
            surface: pbe._dial(surface, scheme, lost, SERVICE)
            for surface, scheme in (("gateway", "http"), ("data", "http"), ("history", "tcp"))
        }
        routed = pbe._routed_check("gateway", pbe._runtime())
    check(
        cid,
        f"a declared name that does not resolve is that class on each kind of function "
        f"({unresolved}), and the routed check keeps it per destination ({routed})",
        set(unresolved.values()) == {"unreachable:name_not_resolved"}
        and routed[0] == "0/1"
        and routed[1]["results"] == {"gw": "unreachable:name_not_resolved"},
    )


def _sample() -> pb.PrivateBoundary:
    return pb.parse_private_boundary(_document())


def test_measurement() -> None:
    """The collector's own raw calls are a measurement of the boundary, held to three rules:
    the control dial reaches only the collector's listener, the resolver is asked for one
    fixed name, and the API application never imports the collector (it stays a command)."""
    import ast
    import inspect

    cid = "FTF-H027-P3C2-MEASURE"
    tree = ast.parse(COLLECTOR.read_text(encoding="utf-8"))
    functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    control = functions["_control"]
    dials = [
        c
        for c in ast.walk(control)
        if isinstance(c, ast.Call) and ast.unparse(c.func) == "socket.create_connection"
    ]
    check(
        cid,
        "the control dial takes only the listener and dials the loopback literal on the port "
        "read from the listener's own socket inside the function",
        list(inspect.signature(pbe._control).parameters) == ["listener"]
        and len(dials) == 1
        and ast.unparse(dials[0].args[0]) == "(_LOOPBACK, port)"
        and "host, port = listener._sock.getsockname()[:2]" in ast.unparse(control)
        and pbe._LOOPBACK == "127.0.0.1",
    )
    dialled: list[Any] = []

    class _Elsewhere:
        count = 0

        class _sock:  # noqa: N801 -- stands in for the listener's socket attribute
            @staticmethod
            def getsockname() -> tuple[str, int]:
                return ("10.9.8.7", 9)

        @staticmethod
        def settle(_want: int) -> int:
            return 1

    def record(address: Any, **_k: object) -> Any:
        dialled.append(address)
        raise OSError("not dialled in this test")

    with _patched(pbe.socket, "create_connection", record):
        stand_in: Any = _Elsewhere()
        reached = pbe._control(stand_in)
    check(
        cid,
        f"a listener not bound to loopback is never dialled ({reached}, {dialled})",
        reached is False and dialled == [],
    )
    assigned = [
        n
        for n in tree.body
        if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "PUBLIC_NAME"
    ]
    lookups = [
        ast.unparse(c)
        for c in ast.walk(tree)
        if isinstance(c, ast.Call) and ast.unparse(c.func) in ("_lookup", "socket.getaddrinfo")
    ]
    check(
        cid,
        f"the resolver is asked for one fixed name, a module constant ({lookups})",
        len(assigned) == 1
        and isinstance(assigned[0].value, ast.Constant)
        and assigned[0].value.value == "example.com"
        and sorted(lookups)
        == ["_lookup(PUBLIC_NAME)", "socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)"]
        and "PUBLIC_NAME"
        not in {
            ast.unparse(t)
            for n in ast.walk(tree)
            if isinstance(n, ast.AugAssign)
            for t in [n.target]
        },
    )
    # The collector dials through the boundary's own functions only: it imports no product
    # wrapper (several are not wired into the product, and importing them would overstate
    # wiring in the data-flow map).
    imported = sorted(
        {
            str(node.module) if isinstance(node, ast.ImportFrom) else alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in node.names
            if not (isinstance(node, ast.ImportFrom) and node.module is None)
        }
    )
    product = [
        m for m in imported if m and m.split(".")[0] in ("app", "apps", "workers", "packages")
    ]
    check(
        cid,
        f"the collector imports only the boundary's own modules ({product})",
        product
        == [
            "packages.security",
            "packages.security.browser_origin",
            "packages.security.outbound_guard",
            "packages.security.url_policy",
            "packages.security.zero_egress_qualification_report",
        ]
        and "import_module" not in COLLECTOR.read_text(encoding="utf-8")
        and "__import__" not in COLLECTOR.read_text(encoding="utf-8"),
    )
    # Each surface is dialled through the function its checks' kind names, on that surface.
    calls: list[tuple[str, str]] = []

    def spy(name: str) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, str(kwargs.get("surface", "telemetry"))))
            raise pb.DestinationOutsideBoundaryError("spy")

        return call

    with contextlib.ExitStack() as stack:
        for name in (
            "guarded_fetch_in_boundary",
            "guarded_stream_fetch_in_boundary",
            "urlopen_in_boundary",
            "send_boundary_telemetry",
        ):
            stack.enter_context(_patched(pb, name, spy(name)))
        stack.enter_context(_patched(pb, "runtime_private_boundary", lambda: _sample()))
        for surface in SURFACES:
            if ENTRY[surface] in ("connect_in_boundary", "require_browser_origin_in_boundary"):
                continue
            call = pbe._entry(surface)
            _outcome(partial(call, "http://127.0.0.1:9/", 1.0))
    want_calls = [
        (ENTRY[s], s)
        for s in SURFACES
        if ENTRY[s] not in ("connect_in_boundary", "require_browser_origin_in_boundary")
    ]
    check(
        cid,
        f"each surface is dialled through its own boundary function ({calls})",
        calls == want_calls,
    )
    check(
        cid,
        "an unknown surface has no entry",
        type(_outcome(lambda: pbe._entry("embedding"))) is KeyError,
    )
    importers = [
        p.relative_to(ROOT).as_posix()
        for p in sorted((ROOT / "apps" / "api" / "app").rglob("*.py"))
        if p != COLLECTOR and "private_boundary_evidence" in p.read_text(encoding="utf-8")
    ]
    check(
        cid,
        f"nothing in the API application imports the collector: it stays a command ({importers})",
        importers == [],
    )


FAULTS: list[tuple[Path, str, str, str]] = [
    (
        COLLECTOR,
        "the control dial takes a caller-supplied host",
        r"def _control\(listener: _Listener\) -> bool:",
        "def _control(listener: _Listener, target: str = _LOOPBACK) -> bool:",
    ),
    (
        COLLECTOR,
        "the control dial follows whatever address the socket reports",
        r"    if host != _LOOPBACK:\n        return False\n",
        "",
    ),
    (
        COLLECTOR,
        "the control dial's port not read from the listener's socket",
        r"    host, port = listener\._sock\.getsockname\(\)\[:2\]",
        "    host, port = _LOOPBACK, listener.port",
    ),
    (
        COLLECTOR,
        "the probe name taken from the environment",
        r'PUBLIC_NAME = "example\.com"',
        'PUBLIC_NAME = os.environ.get("SOVRA_EVIDENCE_NAME", "example.com")',
    ),
    (
        COLLECTOR,
        "the resolver asked for a name built from its input",
        r"            answer\[\"addresses\"\] = _lookup\(PUBLIC_NAME\)",
        '            answer["addresses"] = _lookup(sorted(declared_hosts or {PUBLIC_NAME})[0])',
    ),
    (
        COLLECTOR,
        "the collector imports a product wrapper again",
        r"from packages\.security\.url_policy import ConnectionPolicy\n",
        "from packages.security.url_policy import ConnectionPolicy\n"
        "from packages.litellm_client import gateway_transport  # noqa: F401\n",
    ),
    (
        COLLECTOR,
        "a surface dialled on another surface's name",
        r"pb\.guarded_fetch_in_boundary\(url, policy, surface=surface, timeout=t\)",
        'pb.guarded_fetch_in_boundary(url, policy, surface="gateway", timeout=t)',
    ),
    (
        ROOT / "apps" / "api" / "app" / "main.py",
        "the API application imports the collector",
        r"from packages\.security\.privacy_boundary import runtime_private_boundary\n",
        "from packages.security.privacy_boundary import runtime_private_boundary\n"
        "from app.services import private_boundary_evidence  # noqa: F401\n",
    ),
    (
        COLLECTOR,
        "a refusal counted without the listener check",
        r'    if outcome == "refused" and connections == 0 and control:',
        '    if outcome == "refused" and control:',
    ),
    (
        COLLECTOR,
        "the control dial removed",
        r"    control = _control\(listener\)\n",
        "    control = True\n",
    ),
    (
        COLLECTOR,
        "a declared destination unreachable yet routed passed",
        r'    reached = sum\(1 for outcome in results\.values\(\) if outcome == "reached"\)',
        "    reached = len(results)",
    ),
    (
        COLLECTOR,
        "an unknown failure given a guessed cause",
        r'    return "unclassified"\n',
        '    return "connection_refused"\n',
    ),
    (
        COLLECTOR,
        "the cause of an unreached destination dropped",
        r'    return f"unreachable:\{_cause\(exc\)\}"',
        '    return "unreachable"',
    ),
    (
        COLLECTOR,
        "an untrusted certificate read as a refused connection",
        r'\(ssl\.SSLCertVerificationError, "tls_untrusted"\)',
        '(ssl.SSLCertVerificationError, "connection_refused")',
    ),
    (
        COLLECTOR,
        "a DNS answer read as closed",
        r'    if answer\.get\("addresses"\):\n        return "answered", answer\n',
        "",
    ),
    (
        COLLECTOR,
        "a transport failure read as reached",
        r"    except Exception as exc:  # noqa: BLE001[^\n]*\n        return _unreachable\(exc\)",
        '    except Exception:  # noqa: BLE001\n        return "reached"',
    ),
    (
        COLLECTOR,
        "any connection failure read as the typed refusal",
        r"    return pb\.BOUNDARY_REFUSALS\n",
        "    return (*pb.BOUNDARY_REFUSALS, OSError)\n",
    ),
    (
        COLLECTOR,
        "a failed guarded dial read as the typed refusal",
        r"        return \(OutboundPolicyError,\)\n",
        "        return (Exception,)\n",
    ),
    (
        COLLECTOR,
        "manifest_bound asserted, not observed",
        r"    bound = \(reloaded\.boundary_id, reloaded\.digest\) == [^\n]*\n",
        "    bound = True\n",
    ),
    (
        COLLECTOR,
        "the listener on a declared port",
        r"            if \(_LOOPBACK, sock\.getsockname\(\)\[1\]\) not in declared:\n"
        r"                break\n",
        "            break\n",
    ),
    (
        COLLECTOR,
        "evidence not bound to the boundary's digest",
        r'"boundary_digest": boundary\.digest',
        '"boundary_digest": "0" * 64',
    ),
    (
        COLLECTOR,
        "nothing declared counted as a failure of the surface",
        r"    if not endpoints:\n        return NONE_DECLARED, \{\"declared\": 0\}\n",
        "",
    ),
    (
        REPORT,
        "evidence from another digest accepted",
        r'        or bound\.get\("boundary_digest"\) != boundary\.digest\n',
        "",
    ),
    (
        REPORT,
        "evidence from another boundary id accepted",
        r'        bound\.get\("boundary_id"\) != boundary\.boundary_id\n        or ',
        "        ",
    ),
    (
        REPORT,
        "the binding not checked at all",
        r"    elif unbound:\n        status = \"failed\"\n        reasons \+= unbound\n",
        "",
    ),
    (
        REPORT,
        "unreadable evidence named for the probe dropped for the not_run reason",
        r"                claimed_id = named if named in PROBES else None\n",
        "                claimed_id = None\n",
    ),
    (
        REPORT,
        "a malformed build commit record accepted",
        r'    if _COMMIT_ID\.fullmatch\(text\) is None or set\(text\) == \{"0"\}:\n',
        "    if not text:\n",
    ),
    (
        REPORT,
        "the all-zero placeholder accepted as a commit",
        r' or set\(text\) == \{"0"\}:',
        ":",
    ),
    (
        REPORT,
        "git metadata that cannot name a commit: the record used unchecked",
        r"        if recorded is not None and not \(root / \"\.git\"\)\.exists\(\):",
        "        if recorded is not None:",
    ),
    (
        REPORT,
        "unreadable evidence attributed to the boundary probe whatever its file name",
        r"                claimed_id = named if named in PROBES else None\n",
        "                claimed_id = BOUNDARY_PROBE\n",
    ),
    (
        REPORT,
        "a build record overrides the checkout",
        r"    if recorded not in \(None, out\[:40\]\):\n        raise [^\n]*\n",
        "    if recorded is not None:\n        return recorded\n",
    ),
    (
        REPORT,
        "no record and no git metadata: a guessed commit",
        r"        raise ZeroEgressReportError\(\"cannot read the git commit being qualified\"\)"
        r" from exc\n",
        '        return "0" * 40\n',
    ),
    (
        ROOT / "infra" / "internal" / "compose.yaml",
        "a default build commit declared in the compose file",
        r"build: &factory-build \{context: \.\./\.\., "
        r"dockerfile: infra/internal/factory/Dockerfile\}",
        "build: &factory-build {context: ../.., dockerfile: infra/internal/factory/Dockerfile, "
        "args: {SOVRA_BUILD_COMMIT: unrecorded}}",
    ),
    (
        ROOT / "infra" / "internal" / "factory" / "Dockerfile",
        "the image records nothing",
        r"RUN printf '%s' \"\$SOVRA_BUILD_COMMIT\" > /srv/sovra/BUILD_COMMIT\n",
        "",
    ),
    (
        REPORT,
        "a missing check tolerated",
        r'    elif "not_run" in statuses or "unverified" in statuses or "missing" in statuses:',
        '    elif "not_run" in statuses or "unverified" in statuses:',
    ),
    (
        REPORT,
        "a partly reached surface passed",
        r"    return match is not None and match\.group\(1\) == match\.group\(2\)",
        "    return match is not None",
    ),
    (
        REPORT,
        "evidence with no boundary enforced accepted",
        r"    if path is None:\n        return \[\"private boundary evidence[^\n]*\n",
        "    if path is None:\n        return []\n",
    ),
    (
        REPORT,
        "the DNS check dropped from the required list",
        r'    checks\.append\(\("dns_forwarding_closed", "dns", "no_answer"\)\)\n',
        "",
    ),
    (
        BOUNDARY,
        "no event for a manifest that does not load",
        r"            _record_manifest_invalid\(exc\)\n",
        "",
    ),
    (
        BOUNDARY,
        "a manifest that does not load cached as no boundary (fail open)",
        r"            _record_manifest_invalid\(exc\)\n            raise\n",
        "            _record_manifest_invalid(exc)\n" '            _RUNTIME["boundary"] = None\n',
    ),
    (
        BOUNDARY,
        "the event carries the error text",
        r'    _REFUSAL_LOGGER\.error\("%s", event\.fields\["message_code"\]\)',
        '    _REFUSAL_LOGGER.error("%s %s", event.fields["message_code"], exc)',
    ),
    (
        ORIGIN,
        "a non-canonical origin admitted",
        r'    if origin != written or port == default or netloc\.endswith\(":"\):\n'
        r"        return None\n",
        "",
    ),
    (
        ORIGIN,
        "the default port written out admitted",
        r" or port == default or netloc",
        " or netloc",
    ),
    (
        HELM_BOUNDARY,
        "the chart renders a mismatched browser origin",
        r"      \{\{- fail \(printf \"provided\.browserOrigin must be[^\n]*\n",
        "",
    ),
]


def run_faults() -> None:
    this = Path(__file__).resolve()
    originals = {p: p.read_text(encoding="utf-8") for p, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, lambda _m, r=replacement: r, originals[path], count=1)  # type: ignore[misc]
            check("FTF-H027-P3C2-FAULT", f"fault pattern matches: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(this)],
                    env={
                        **os.environ,
                        "FTFH027P3C2_SUITE_FAULT": "1",
                        "PYTHONDONTWRITEBYTECODE": "1",
                    },
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P3C2-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            if path.read_text(encoding="utf-8") != text:
                path.write_text(text, encoding="utf-8")


def main() -> int:
    saved = os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    tmp = Path(tempfile.mkdtemp(prefix="ftfh027p3c2-"))
    logging.getLogger("sovra.boundary").setLevel(logging.CRITICAL + 1)
    try:
        test_collect(tmp)
        test_refused(tmp)
        test_routed(tmp)
        test_dns(tmp)
        test_bound(tmp)
        logging.getLogger("sovra.boundary").setLevel(logging.NOTSET)
        test_event(tmp)
        logging.getLogger("sovra.boundary").setLevel(logging.CRITICAL + 1)
        test_origin()
        test_commit_record(tmp)
        test_exact_values(tmp)
        test_cause(tmp)
        test_measurement()
        test_chart()
        test_cli(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if saved is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = saved
    if (
        os.environ.get("FTFH027P3C2_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P3c-2: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P3c-2: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
