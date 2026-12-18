#!/usr/bin/env python3
"""FTF-H027-F10 -- blocked-egress counters (H027 C18).

Control-plane ruling (2026-12-17): proven by per-surface, per-code counts of real refusals
through private_boundary_evidence, with a fault.

  COUNT    every refusal the boundary records is counted by (surface, code) for the life of the
           process (packages/security/privacy_boundary.py `refusal_counts`): a real refused dial
           through each egress surface's boundary function adds exactly one count on that
           surface; a dial that reaches its declared destination, and a transport failure
           (Law 17: an outage, not a refusal), add none; unlike the bounded log (1024), a count
           is never dropped.
  COLLECT  the per-deployment evidence (apps/api/app/services/private_boundary_evidence.py)
           records `blocked_egress_counted`: `counted` only when every egress surface's
           refused dial added exactly one count on that surface under one code; its detail
           holds the per-surface counts and the process's counters; `browser` (ingress) is
           listed as not counted.
  REPORT   the FTF-0909 report requires the check (packages/security/
           zero_egress_qualification_report.py): evidence without it is refused, and a check
           that is not `counted` fails the probe.
  FAULT    a recorder that drops one surface's count, one that counts twice, one that books a
           surface's refusal on another surface, frozen counters, and a counter that is never
           incremented each make the check `not_counted` (naming the surface) and fail the probe;
           the judgement is also run on hand-made counts (absent, misbooked, unknown, twice,
           an extra key, nothing at all).

The counters are per process: the collector runs as its own process (`python -m
app.services.private_boundary_evidence`), so a refusal another thread recorded during a dial
window would only make the check fail closed.

The collector's other checks are FTF-H027-P3c-2's (tests/tasks/test_ftf_h027_p3c2.py, whose
helpers this file reuses).

Run directly: uv run python3 tests/tasks/test_ftf_h027_f10.py
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_ftf_h027_p3c2 as p3  # noqa: E402
import tmp_scope  # noqa: E402, F401  (FTF-TEST-TMPDIR-F1: ftf* scratch dirs removed at exit)

pb = p3.pb
pbe = p3.pbe
zeq = p3.zeq

FAILURES: list[str] = []
EGRESS = tuple(s for s in zeq.BOUNDARY_EVIDENCE_SURFACES if s != "browser")
CHECK = "blocked_egress_counted"


def check(cid: str, description: str, condition: bool) -> None:
    print(f"  {'ok  ' if condition else 'FAIL'} [{cid}] {description}", flush=True)
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


def _scheme(surface: str) -> str:
    return "tcp" if surface == "history" else "http"


def test_count(tmp: Path) -> None:
    cid = "FTF-H027-F10-COUNT"
    check(cid, "refusal_counts is exported", "refusal_counts" in pb.__all__)
    with p3._enforced(p3._full(), tmp):
        undeclared = p3._dead_port()
        for surface in EGRESS:
            before = pb.refusal_counts()
            outcome = pbe._dial(surface, _scheme(surface), "127.0.0.1", undeclared)
            delta = pbe._counted(before, pb.refusal_counts())
            check(
                cid,
                f"{surface}: a refused dial is counted once on its surface ({outcome}, {delta})",
                outcome == "refused"
                and len(delta) == 1
                and next(iter(delta)).startswith(f"{surface}/")
                and next(iter(delta.values())) == 1
                and not next(iter(delta)).endswith("/")
                and next(iter(delta)) != f"{surface}/profile_refused",
            )
        before = pb.refusal_counts()
        reached = pbe._dial("data", "http", "127.0.0.1", p3.SERVICE)
        check(
            cid,
            f"a dial that reaches its declared destination is not counted ({reached})",
            reached == "reached" and pb.refusal_counts() == before,
        )
    dead = p3._dead_port()
    with p3._enforced(p3._document(data=[p3._ep("down", dead)]), tmp):
        before = pb.refusal_counts()
        down = pbe._dial("data", "http", "127.0.0.1", dead)
        check(
            cid,
            f"a declared destination that is down is an outage, not counted ({down})",
            down.startswith("unreachable:") and pb.refusal_counts() == before,
        )
    # Past the bounded log: the log keeps its last 1024, the count keeps every refusal.
    exc = pb.InvalidBoundaryRequestError("count probe")
    key = ("data", str(getattr(exc, "code", "profile_refused")))
    before_n = pb.refusal_counts().get(key, 0)
    for _ in range(1100):
        pb._record_refusal("data", exc)
    check(
        cid,
        "1100 refusals: the log is bounded at 1024, the counter holds all 1100",
        len(pb.refusal_events()) == 1024 and pb.refusal_counts().get(key, 0) - before_n == 1100,
    )
    before = pb.refusal_counts()
    pb._record_refusal("not-a-surface", exc)
    pb._record_manifest_invalid(pb.InvalidBoundaryManifestError("m"))
    delta = pbe._counted(before, pb.refusal_counts())
    check(
        cid,
        f"an unknown surface and an invalid manifest are counted as unknown ({delta})",
        set(delta) == {f"unknown/{key[1]}", "unknown/boundary_manifest_invalid"},
    )
    check(cid, "the counters are a copy (a caller cannot edit them)", _copy_safe())
    # A surface is counted under its own name only when it is spelled exactly: any other
    # spelling is `unknown` (never normalised onto a surface).
    for spelling in (" data", "data ", "DATA", "Data", "da ta"):
        before = pb.refusal_counts()
        pb._record_refusal(spelling, exc)
        delta = pbe._counted(before, pb.refusal_counts())
        check(
            cid,
            f"the surface spelled {spelling!r} is counted as unknown ({delta})",
            delta == {f"unknown/{key[1]}": 1},
        )


def _copy_safe() -> bool:
    counts = pb.refusal_counts()
    counts[("data", "edited")] = 99
    return ("data", "edited") not in pb.refusal_counts()


def _collect(tmp: Path, name: str) -> tuple[dict[str, str], dict[str, Any], dict[str, Any]]:
    out = tmp / name
    with p3._enforced(p3._full(), tmp), p3._patched(pbe, "_lookup", p3._no_dns):
        path = pbe.collect(out)
        probe = p3._probe(out)
    detail = (
        json.loads((out / f"{CHECK}.json").read_bytes()) if (out / f"{CHECK}.json").exists() else {}
    )
    if not detail:
        found = list(out.rglob(f"{CHECK}.json"))
        detail = json.loads(found[0].read_bytes()) if found else {}
    return p3._observed(path), detail, probe


def _probe_check(probe: dict[str, Any]) -> str:
    for c in probe.get("checks") or []:
        if c.get("check_id") == CHECK:
            return str(c.get("status"))
    return "absent"


def test_collect(tmp: Path) -> None:
    cid = "FTF-H027-F10-COLLECT"
    observed, detail, probe = _collect(tmp, "clean")
    counted = detail.get("counted") or {}
    check(
        cid,
        f"the evidence records {CHECK}: counted ({observed.get(CHECK)})",
        observed.get(CHECK) == "counted",
    )
    check(
        cid,
        f"each of the 12 egress surfaces counted once under its own code ({counted})",
        sorted(counted) == sorted(EGRESS)
        and all(
            len(d) == 1 and next(iter(d)).startswith(f"{s}/") and next(iter(d.values())) == 1
            for s, d in counted.items()
        )
        and detail.get("uncounted") == [],
    )
    check(
        cid,
        "browser is listed as ingress, not counted; the process counters are in the detail",
        "browser" in (detail.get("not_counted") or {})
        and "browser" not in counted
        and all(k.split("/", 1)[0] in (*EGRESS, "unknown") for k in detail.get("counters") or {})
        and all((detail.get("counters") or {}).get(k, 0) >= 1 for d in counted.values() for k in d),
    )
    check(
        cid,
        f"the report passes the check ({_probe_check(probe)}, probe {probe.get('status')})",
        _probe_check(probe) == "passed",
    )


def test_report(tmp: Path) -> None:
    cid = "FTF-H027-F10-REPORT"
    required = zeq.PROBES[p3.PROBE].required_checks
    check(
        cid,
        "the probe requires blocked_egress_counted (boundary_counter, counted), before dns",
        (CHECK, "boundary_counter", "counted") in required
        and [c[0] for c in required][-2:] == [CHECK, "dns_forwarding_closed"],
    )
    with p3._enforced(p3._full(), tmp):
        checks = [
            {"check_id": c[0], "observed": "not_run", "reason": "r"}
            for c in required
            if c[0] != CHECK
        ]
        missing = p3._outcome(
            lambda: zeq.write_probe_evidence(
                tmp / "w-missing",
                p3.PROBE,
                checks,
                {"boundary-manifest": b"m"},
                hashlib.sha256(b"m").hexdigest(),
            )
        )
    check(
        cid,
        f"evidence without the counter check is refused ({missing!r})",
        type(missing) is zeq.InvalidEvidenceError,
    )


def test_live_judge() -> None:
    """The placements' live judge (tests/integration/boundary_evidence_probe.py) pins the check:
    absent or not_counted is a problem."""
    cid = "FTF-H027-F10-LIVE"
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "boundary_evidence_probe", ROOT / "tests" / "integration" / "boundary_evidence_probe.py"
    )
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    surfaces = zeq.BOUNDARY_EVIDENCE_SURFACES
    good: dict[str, Any] = {
        "exit": 0,
        "subject": {"boundary_id": "b", "boundary_digest": "d"},
        "boundary": {"boundary_id": "b", "boundary_digest": "d"},
        "declared": {s: 0 for s in surfaces},
        "observed": {
            "manifest_bound": "bound",
            "dns_forwarding_closed": "no_answer",
            CHECK: "counted",
        },
        "record": "a" * 40,
        "commit": "a" * 40,
        "probe": {"status": "passed", "reasons": []},
        "raw": {},
    }
    for s in surfaces:
        good["observed"][f"{s}_refused"] = "refused_no_connection"
        good["observed"][f"{s}_routed"] = "none_declared"
    absent = json.loads(json.dumps(good))
    del absent["observed"][CHECK]
    bad = json.loads(json.dumps(good))
    bad["observed"][CHECK] = "not_counted"
    found_good = probe.problems(good, "no_answer", "a" * 40)
    found_absent = probe.problems(absent, "no_answer", "a" * 40)
    found_bad = probe.problems(bad, "no_answer", "a" * 40)
    check(
        cid,
        f"the live judge accepts counted, and flags it absent or not_counted "
        f"({found_good}, {found_absent}, {found_bad})",
        found_good == []
        and any(CHECK in f for f in found_absent)
        and any(CHECK in f for f in found_bad),
    )


def test_counter_check() -> None:
    """The judgement itself, on hand-made counts."""
    cid = "FTF-H027-F10-JUDGE"
    good = {s: {f"{s}/security_profile_route_blocked": 1} for s in EGRESS}
    cases: list[tuple[str, dict[str, dict[str, int]], str, list[str]]] = [
        ("every surface once on its own surface", good, "counted", []),
        ("nothing counted at all", {}, "not_counted", sorted(EGRESS)),
        (
            "one surface absent",
            {s: d for s, d in good.items() if s != "data"},
            "not_counted",
            ["data"],
        ),
        (
            "one surface booked on another",
            {**good, "history": {"data/x": 1}},
            "not_counted",
            ["history"],
        ),
        (
            "one surface booked as unknown",
            {**good, "judge": {"unknown/x": 1}},
            "not_counted",
            ["judge"],
        ),
        (
            "one surface counted twice",
            {**good, "source": {"source/x": 2}},
            "not_counted",
            ["source"],
        ),
        (
            "one surface plus another key",
            {**good, "review": {"review/x": 1, "unknown/y": 1}},
            "not_counted",
            ["review"],
        ),
    ]
    for label, counted, want, uncounted in cases:
        observed, detail = pbe._counter_check(counted)
        check(
            cid,
            f"{label}: {want}, uncounted {uncounted} ({observed}, {detail['uncounted']})",
            observed == want and detail["uncounted"] == uncounted,
        )


def _dropping(surface: str) -> Any:
    real = pb._record_refusal

    def record(name: object, exc: BaseException) -> None:
        if name != surface:
            real(name, exc)

    return record


def _misbooking(surface: str, onto: str) -> Any:
    real = pb._record_refusal

    def record(name: object, exc: BaseException) -> None:
        real(onto if name == surface else name, exc)

    return record


def _doubling(surface: str) -> Any:
    real = pb._record_refusal

    def record(name: object, exc: BaseException) -> None:
        real(name, exc)
        if name == surface:
            real(name, exc)

    return record


def test_faults(tmp: Path) -> None:
    cid = "FTF-H027-F10-FAULT"
    frozen = pb.refusal_counts()
    faults = [
        (
            "a recorder that drops the history surface",
            "_record_refusal",
            _dropping("history"),
            ["history"],
        ),
        (
            "a recorder that drops the review surface",
            "_record_refusal",
            _dropping("review"),
            ["review"],
        ),
        (
            "a recorder that counts telemetry twice",
            "_record_refusal",
            _doubling("telemetry"),
            ["telemetry"],
        ),
        (
            "a recorder that books history's refusal on data",
            "_record_refusal",
            _misbooking("history", "data"),
            ["history"],
        ),
        ("frozen counters", "refusal_counts", lambda: dict(frozen), sorted(EGRESS)),
    ]
    for n, (label, name, value, uncounted) in enumerate(faults):
        with p3._patched(pb, name, value):
            observed, detail, probe = _collect(tmp, f"fault-{n}")
        check(
            cid,
            f"{label}: not_counted, naming {uncounted}, and the probe fails it "
            f"({observed.get(CHECK)}, {detail.get('uncounted')}, {_probe_check(probe)})",
            observed.get(CHECK) == "not_counted"
            and detail.get("uncounted") == uncounted
            and _probe_check(probe) == "failed",
        )
    # The counter itself: a refusal the log records but the counter does not.
    with p3._patched(pb, "_REFUSAL_COUNTS", _Frozen()):
        observed, detail, probe = _collect(tmp, "fault-counter")
    check(
        cid,
        f"a counter that is never incremented: not_counted ({observed.get(CHECK)})",
        observed.get(CHECK) == "not_counted" and _probe_check(probe) == "failed",
    )


class _Frozen(collections.Counter[tuple[str, str]]):
    def __setitem__(self, key: tuple[str, str], value: int) -> None:
        return None


def main() -> int:
    saved = os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    tmp = Path(tempfile.mkdtemp(prefix="ftfh027f10-"))
    logging.getLogger("sovra.boundary").setLevel(logging.CRITICAL + 1)
    try:
        test_count(tmp)
        test_collect(tmp)
        test_report(tmp)
        test_counter_check()
        test_live_judge()
        test_faults(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if saved is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = saved
    failures = FAILURES + p3.FAILURES
    if failures:
        print("\n".join(failures))
        print(f"FTF-H027-F10: {len(failures)} failure(s)")
        return 1
    print("FTF-H027-F10: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
