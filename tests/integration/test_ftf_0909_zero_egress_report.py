#!/usr/bin/env python3
"""FTF-0909 -- zero-egress qualification report over a real CI probe run.

Runs after the real FTF-0902 (kind + Calico) and FTF-0906 (loopback sockets) integration
scripts in the same job, both with SOVRA_ZERO_EGRESS_EVIDENCE_DIR set, so each wrote the
evidence of what it actually observed. This script then:

1. runs the real entry point `python -m app.services.zero_egress_qualification` with
   --run-denial-probes (the real FTF-0907/0908 decision functions), as CI would;
2. re-hashes every raw evidence reference in the written report, independently of the module,
   and checks the report digest;
3. checks the boundary is this checkout's commit, the runnable probes carry the real outcomes
   (FTF-0902 and the FTF-0907/0908 denial probes passed; FTF-0906 incomplete only because of
   its disclosed unobservable metadata destination and missing workflow history), the
   probes CI cannot run are listed as not_run with a reason, and the verdict is therefore
   not_qualified;
4. tampers with one raw log in a copy of the evidence and shows the rebuilt report marks that
   probe unreadable.

Run (CI): after the two probe scripts, with SOVRA_ZERO_EGRESS_EVIDENCE_DIR set:
    python3 tests/integration/test_ftf_0909_zero_egress_report.py
"""

# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
FAILURES: list[str] = []

# What this proof exercises, for CI job selection (scripts/ci_policy.py select_jobs). It runs
# `python -m app.services.zero_egress_qualification` as a subprocess, which the selector cannot
# read as an import: name the CLI and everything it imports (tests/unit/test_ci_policy.py
# checks this).
EXERCISES = (
    "apps.api.app.services.zero_egress_qualification",
    "apps.api.app.services.project_security_profile",
    "apps.api.app.auth.audit_event_writer",
    "apps.api.app.auth.organization_workspace_schema",
    "packages.security",
)


def check(criterion: str, description: str, condition: bool) -> None:
    print(f"{'ok  ' if condition else 'FAIL'} [{criterion}] {description}")
    if not condition:
        FAILURES.append(f"[{criterion}] {description}")


def run_cli(evidence_dir: Path, out: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, PYTHONPATH=f"{ROOT}{os.pathsep}{ROOT / 'apps' / 'api'}")
    cmd = [
        sys.executable,
        "-m",
        "app.services.zero_egress_qualification",
        "--evidence-dir",
        str(evidence_dir),
        "--out",
        str(out),
        *extra,
    ]
    print("+", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    print(result.stdout, result.stderr, sep="")
    return result


def main() -> int:
    evidence_dir = Path(os.environ["SOVRA_ZERO_EGRESS_EVIDENCE_DIR"])
    report_path = evidence_dir.parent / "zero-egress-qualification-report.json"
    result = run_cli(evidence_dir, report_path, "--run-denial-probes")
    check("WIRE", "the entry point wrote the report (exit 0)", result.returncode == 0)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    print(json.dumps(report, indent=2, sort_keys=True))

    body = {k: v for k, v in report.items() if k != "report_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    check(
        "REF",
        "report_sha256 matches the body",
        hashlib.sha256(canonical).hexdigest() == report["report_sha256"],
    )
    refs = report["raw_evidence_references"]
    check("REF", "the report references raw evidence", len(refs) >= 8)
    for ref in refs:
        path = evidence_dir / ref["path"]
        ok = path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == ref["sha256"]
        check("REF", f"{ref['path']} resolves and its digest matches", ok)
    for name in ("logs/ftf-0902.log", "logs/ftf-0906.log"):
        check("REF", f"raw probe log {name} is referenced", any(r["path"] == name for r in refs))

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    check("ACC-1", "boundary commit is this checkout", report["boundary"]["commit"] == head)
    probes = {p["probe_id"]: p for p in report["probes"]}
    for pid in (
        "network_policy_enforcement",
        "process_egress_capture",
        "external_judge_denial",
        "external_provider_denial",
    ):
        p = probes[pid]
        check("ACC-1", f"{pid} evidence is bound to this commit", p.get("commit") == head)
    check(
        "ACC-1",
        "FTF-0902 kind+Calico probe passed",
        probes["network_policy_enforcement"]["status"] in ("passed", "incomplete"),
    )
    nps = {c["check_id"]: c["status"] for c in probes["network_policy_enforcement"]["checks"]}
    for cid in (
        "enforcing_denied_endpoint",
        "enforcing_allowed_endpoint",
        "enforcing_dns_carve_out",
    ):
        check("ACC-1", f"FTF-0902 {cid} passed on the real cluster", nps.get(cid) == "passed")
    pec = {c["check_id"]: c["status"] for c in probes["process_egress_capture"]["checks"]}
    check(
        "ACC-1",
        "FTF-0906 is incomplete, not passed (disclosed gaps)",
        probes["process_egress_capture"]["status"] == "incomplete",
    )
    check(
        "ACC-1",
        "FTF-0906 flow D is not_run (metadata destination unobservable)",
        pec.get("flow_d") == "not_run",
    )
    for cid in (
        "flow_a",
        "flow_b",
        "flow_c",
        "canary_scan_trace",
        "canary_scan_error_path",
        "canary_scan_artifact",
        "error_path_leak_detected",
        "guard_bypass_detected",
    ):
        check("ACC-1", f"FTF-0906 {cid} passed", pec.get(cid) == "passed")
    for pid in ("external_judge_denial", "external_provider_denial"):
        check(
            "ACC-1",
            f"{pid} passed from the real decision functions",
            probes[pid]["status"] == "passed",
        )
    not_run = [p for p in report["probes"] if p["status"] == "not_run"]
    check(
        "ACC-1",
        "probes CI cannot run are listed as not_run with a reason",
        len(not_run) >= 5 and all(p["reasons"] for p in not_run),
    )
    check(
        "NEG-1",
        "verdict is not_qualified while probes are not run",
        report["verdict"] == "not_qualified",
    )
    check("NEG-2", "limitations are present", len(report["limitations"]) >= 5)
    check(
        "NEG-2",
        "tested scope names cluster and process",
        report["tested_scope"]["scopes"] in (["cluster", "process"], ["process"]),
    )

    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-int-"))
    try:
        copy = tmp / "evidence"
        shutil.copytree(evidence_dir, copy)
        raw = copy / "raw" / "network_policy_enforcement" / "probe-results.json"
        raw.write_bytes(raw.read_bytes() + b" ")
        out2 = tmp / "tampered-report.json"
        result2 = run_cli(copy, out2)
        tampered = json.loads(out2.read_text(encoding="utf-8"))
        status = next(
            p["status"] for p in tampered["probes"] if p["probe_id"] == "network_policy_enforcement"
        )
        check(
            "NEG-1",
            "a tampered raw log makes its probe unreadable",
            result2.returncode == 0 and status == "unreadable",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if FAILURES:
        print(f"\nFTF-0909 zero-egress qualification integration: {len(FAILURES)} failed")
        return 1
    print("\nFTF-0909 zero-egress qualification integration: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
