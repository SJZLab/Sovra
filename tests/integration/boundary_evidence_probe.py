"""FTF-H027-P3c-2 -- the per-deployment private-boundary evidence, collected in a live placement.

Shared by tests/integration/test_internal_placement.py (compact: a one-off container of the API
image with the committed manifest) and tests/integration/test_internal_production.py (the chart:
inside the API pod). Both run the same collector, `python -m app.services.private_boundary_evidence`
(called here as its `main`), and pin the placement's TRUE result: every surface refused with no
connection, every declared destination reached, and the placement's own `dns_forwarding_closed`
observation, whatever it is (an answer is a failed check and is pinned as one, never softened).
"""

from __future__ import annotations

import json
from typing import Any

# Runs in the API image. Prints one line `EVIDENCE=<json>`.
EVIDENCE_SCRIPT = r"""
import json, tempfile
from pathlib import Path
from app.services import private_boundary_evidence as pbe
from packages.security import privacy_boundary as pb
out = Path(tempfile.mkdtemp()) / "evidence"
res = {"exit": pbe.main(["--out", str(out)])}
if res["exit"] == 0:
    body = json.loads((out / "private_boundary_enforced.evidence.json").read_text())
    boundary = pb.runtime_private_boundary()
    res["observed"] = {c["check_id"]: c["observed"] for c in body["checks"]}
    res["subject"] = body["subject"]
    res["boundary"] = {"boundary_id": boundary.boundary_id, "boundary_digest": boundary.digest}
    res["declared"] = {s: len(e) for s, e in boundary.surfaces.items()}
    raw = out / "raw" / "private_boundary_enforced"
    res["raw"] = {p.stem: p.read_text()[:2000] for p in sorted(raw.glob("*.json"))}
    # The report, built in the same container (the evidence's commit and image are this one's).
    from packages.security import zero_egress_qualification_report as zeq
    report = zeq.build_qualification_report(out, zeq.current_target())
    row = next(p for p in report["probes"] if p["probe_id"] == "private_boundary_enforced")
    res["probe"] = {"status": row["status"], "reasons": row["reasons"]}
    res["commit"] = body["commit"]
    res["record"] = Path("/srv/sovra/BUILD_COMMIT").read_text()
    # Diagnosis only (never judged): for each declared destination the collector did not reach,
    # the exception types of one more dial through the same boundary function. No value is kept.
    why = {}
    for surface, endpoints in boundary.surfaces.items():
        detail = raw / f"{surface}_routed.json"
        results = json.loads(detail.read_text()).get("results", {}) if detail.exists() else {}
        for e in endpoints:
            if results.get(e.name) == "reached" or surface == "browser":
                continue
            try:
                if surface == "history" or e.scheme not in ("http", "https"):
                    pb.connect_in_boundary(boundary, surface, e.scheme, e.host, e.port, 10).close()
                else:
                    pbe._closing(pbe._entry(surface)(f"{e.scheme}://{e.host}:{e.port}/", 10))
                why[f"{surface}:{e.name}"] = ["no exception"]
            except BaseException as exc:
                chain, seen = [], exc
                while seen is not None and len(chain) < 6:
                    chain.append(type(seen).__name__ + ":" + str(getattr(seen, "code", "")))
                    seen = getattr(seen, "reason", None) if isinstance(
                        getattr(seen, "reason", None), BaseException
                    ) else (seen.__cause__ or seen.__context__)
                why[f"{surface}:{e.name}"] = chain
    print("WHY=" + json.dumps(why))
print("EVIDENCE=" + json.dumps(res))
"""

SURFACES = (
    "source",
    "preview",
    "data",
    "training",
    "judge",
    "registry",
    "history",
    "browser",
    "telemetry",
    "identity",
    "gateway",
    "secrets",
    "review",
)


# The collector's cause classes a pin may name. `unclassified` is not one: an unreached
# destination is pinned only with a cause that explains it.
CAUSE_CLASSES = (
    "tls_untrusted",
    "tls_other",
    "name_not_resolved",
    "connection_refused",
    "connection_reset",
    "timed_out",
)


def parse(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        if line.startswith("EVIDENCE="):
            try:
                got = json.loads(line[len("EVIDENCE=") :])
            except ValueError:
                return {}
            return got if isinstance(got, dict) else {}
    return {}


def why(stdout: str) -> str:
    """The script's diagnosis line for the destinations not reached (printed, never judged)."""
    return next((line for line in stdout.splitlines() if line.startswith("WHY=")), "WHY=none")


# A commit id no checkout has: the value of the deliberately wrong build (the fault).
OTHER_COMMIT = "f" * 40


def head_commit(root: Any) -> str:
    """The checkout's commit, which the Factory image must record at build."""
    import subprocess

    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def problems(
    got: dict[str, Any],
    dns_expected: str,
    head: str,
    unreached: dict[str, dict[str, str]] | None = None,
) -> list[str]:
    """What differs from the placement's pinned result (empty: exactly as pinned). `unreached`
    pins, per `<surface>_routed` check, each declared destination this placement's API process
    does not reach and the cause class the collector recorded for it (`unreachable:<class>`);
    the check fails and the probe reads failed. Every other declared destination is reached."""
    unreached = unreached or {}
    if got.get("exit") != 0:
        return [f"the collector exited {got.get('exit')!r}"]
    observed, declared, raw = (
        got.get("observed") or {},
        got.get("declared") or {},
        got.get("raw") or {},
    )
    found: list[str] = []
    # FTF-H027-F10: every egress surface's refused dial is counted once by the boundary.
    want: dict[str, str] = {
        "manifest_bound": "bound",
        "dns_forwarding_closed": dns_expected,
        "blocked_egress_counted": "counted",
    }
    for surface in SURFACES:
        count = declared.get(surface)
        want[f"{surface}_refused"] = "refused_no_connection"
        want[f"{surface}_routed"] = f"{count}/{count}" if count else "none_declared"
    if not set(unreached) <= {f"{surface}_routed" for surface in SURFACES}:
        return [f"only a routed check can be pinned unreached: {sorted(unreached)}"]
    for check_id, pinned in unreached.items():
        count = declared.get(check_id.removesuffix("_routed")) or 0
        if not pinned or len(pinned) > count:
            return [f"{check_id}: {len(pinned)} pinned unreached of {count} declared"]
        if not set(pinned.values()) <= {f"unreachable:{name}" for name in CAUSE_CLASSES}:
            return [f"{check_id}: a pinned destination needs its cause class: {pinned}"]
        want[check_id] = f"{count - len(pinned)}/{count}"
    for surface in SURFACES:
        check_id = f"{surface}_routed"
        if not declared.get(surface):
            continue
        try:
            results = json.loads(raw.get(check_id, "")).get("results")
        except (ValueError, AttributeError):
            results = None
        if not isinstance(results, dict) or len(results) != declared[surface]:
            found.append(f"{check_id}: no per-destination results ({raw.get(check_id)})")
            continue
        missed = {name: outcome for name, outcome in results.items() if outcome != "reached"}
        if missed != unreached.get(check_id, {}):
            found.append(f"{check_id}: not reached {missed}, pinned {unreached.get(check_id, {})}")
    if set(observed) != set(want):
        found.append(f"checks {sorted(set(observed) ^ set(want))}")
    for check_id, value in want.items():
        if observed.get(check_id) != value:
            found.append(
                f"{check_id}: {observed.get(check_id)!r}, pinned {value!r} ({raw.get(check_id)})"
            )
    if got.get("record") != head or got.get("commit") != head or len(head) != 40:
        found.append(
            f"the image's build record {got.get('record')!r} and the evidence's commit "
            f"{got.get('commit')!r} must be the checkout's {head!r}"
        )
    probe = got.get("probe") or {}
    failed = [f"{check_id}: failed" for check_id in want if check_id in unreached]
    if dns_expected != "no_answer":
        failed.append("dns_forwarding_closed: failed")
    want_probe = {"status": "failed" if failed else "passed", "reasons": failed}
    if probe != want_probe:
        found.append(f"the report's probe row is {probe}, pinned {want_probe}")
    if not got.get("subject") or got.get("subject") != got.get("boundary"):
        found.append("the evidence is not bound to the loaded boundary's id and digest")
    return found
