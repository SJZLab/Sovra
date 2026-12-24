#!/usr/bin/env python3
"""FTF-0909 -- Zero-egress qualification report (no-DB unit and fault tests).

Proves against the real module, with evidence files written by its real writer:

1. ACC-1: the report states the exact boundary (commit, runtime image digest, policy digests),
   the scope actually tested, every probe with its real outcome including failed and not-run
   probes, its limitations, and raw evidence references that resolve with matching digests.
2. NEG-1: no ``qualified`` verdict when a required probe is missing, failed, stale (other
   commit, image digest or policy digest), unreadable, undigested, duplicated, or not run, or
   when unknown evidence is present.
3. NEG-2: no absolute wording; limitations and tested scope always present; a report that
   claims ``qualified`` over a failed probe is refused.
4. NEG-3: a canary result counts only with a resolvable raw scan reference behind it.
5. NEG-4: no report from hand-supplied booleans: status is recomputed from expected/observed,
   a status field in the file is ignored, and the builder takes only an evidence directory.
6. WIRE: the apps/api entry point runs the real FTF-0907/0908 denial probes and writes the
   report; exit codes 0 / 2 (--require-qualified) / 1 (no report).
7. Fault injection (Law 1): each fault in FAULTS is applied to a copy of the module; the
   behavioural probe must change on the named keys.

Run directly: python3 tests/tasks/test_ftf_0909.py
"""

# ruff: noqa: E501

from __future__ import annotations

import contextlib
import functools
import hashlib
import importlib.util
import io
import json
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

# FTF-TEST-TMPDIR-F1: this suite's own ftf* scratch directories are removed at exit.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tmp_scope  # noqa: E402, F401

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.zero_egress_qualification_report as zeq  # noqa: E402

from app.services import zero_egress_qualification as cli  # noqa: E402

MODULE = ROOT / "packages" / "security" / "zero_egress_qualification_report.py"
FAILURES: list[str] = []


def check(criterion: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion}] {description}")


def canon(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def redigest(path: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    """Edit an evidence body and give it a correct digest again (a well-formed lie)."""
    body = json.loads(path.read_bytes())
    body.pop("body_sha256", None)
    mutate(body)
    body["body_sha256"] = sha(canon(body))
    path.write_text(json.dumps(body), encoding="utf-8")


def edit_raw(path: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    """Edit an evidence body WITHOUT re-digesting it."""
    body = json.loads(path.read_bytes())
    mutate(body)
    path.write_text(json.dumps(body), encoding="utf-8")


def passing(mod: Any, probe_id: str) -> tuple[list[dict[str, str]], dict[str, bytes], str]:
    """A complete, honest evidence set for one probe: every required check observed as its
    pinned expectation, each pointing at a raw file, plus the config file."""
    spec = mod.PROBES[probe_id]
    raw = {"probe.log": f"{probe_id} real run log\n".encode()}
    checks = []
    for cid, kind, expected in spec.required_checks:
        ref = "scanned.bin" if kind == "canary_scan" else "probe.log"
        checks.append({"check_id": cid, "observed": expected, "ref": ref})
        if kind == "canary_scan":
            raw["scanned.bin"] = b"GET /sink HTTP/1.1 no marker here\n"
    raw[spec.config_file] = f"config tested by {probe_id}\n".encode()
    return checks, raw, sha(raw[spec.config_file])


def first(body: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(c for c in body["checks"] if c["kind"] == kind)


@contextlib.contextmanager
def runnable_only(mod: Any) -> Iterator[None]:
    saved = mod.PROBES
    mod.PROBES = {k: v for k, v in saved.items() if v.runnable}
    try:
        yield
    finally:
        mod.PROBES = saved


def fixture(mod: ModuleType, base: Path, name: str) -> Path:
    d = base / name
    for probe_id, spec in mod.PROBES.items():
        if spec.runnable:
            checks, raw, config = passing(mod, probe_id)
            mod.write_probe_evidence(d, probe_id, checks, raw, config, root=ROOT)
    return d


def ev(d: Path, probe_id: str) -> Path:
    return d / f"{probe_id}.evidence.json"


def status_of(report: dict[str, Any], probe_id: str) -> str:
    return next(p["status"] for p in report["probes"] if p["probe_id"] == probe_id)


def err(fn: Callable[[], object]) -> str:
    try:
        fn()
    except Exception as exc:
        return type(exc).__name__
    return "accepted"


def behaviour(mod: ModuleType) -> dict[str, Any]:
    """Every outcome the fault table watches, computed against module `mod`."""
    out: dict[str, Any] = {}
    target = mod.current_target(ROOT)
    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-"))
    try:

        def build(d: Path) -> dict[str, Any]:
            return mod.build_qualification_report(d, target, root=ROOT)

        def scenario(name: str, edit: Callable[[Path], object], probe: str) -> str:
            d = fixture(mod, tmp, name)
            edit(d)
            try:
                report = build(d)
            except Exception as exc:
                return type(exc).__name__
            return f"{report['verdict']}/{status_of(report, probe)}"

        with runnable_only(mod):
            d = fixture(mod, tmp, "clean")
            clean = build(d)
            out["clean"] = clean["verdict"]
            out["clean_statuses"] = sorted({p["status"] for p in clean["probes"]})
            out["clean_refs_ok"] = mod.verify_report_references(clean, d)
            out["clean_ref_count"] = len(clean["raw_evidence_references"])
            out["clean_has_limitations"] = len(clean["limitations"]) >= len(mod.BASE_LIMITATIONS)
            out["self_digest_limitation"] = any(
                "self-digests" in x and "not signatures" in x for x in clean["limitations"]
            )
            out["clean_canary"] = next(
                c["status"]
                for p in clean["probes"]
                for c in p.get("checks", [])
                if c["kind"] == "canary_scan"
            )
            lie = dict(clean, verdict="not_qualified")
            out["report_digest_tamper"] = len(mod.verify_report_references(lie, d))
            (d / "raw" / "network_policy_enforcement" / "probe.log").write_bytes(b"edited\n")
            out["refs_after_tamper"] = len(mod.verify_report_references(clean, d))

            out["missing"] = scenario(
                "missing",
                lambda d: ev(d, "external_judge_denial").unlink(),
                "external_judge_denial",
            )
            out["failed"] = scenario(
                "failed",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"),
                    lambda b: b["checks"][0].update(observed="wrong"),
                ),
                "network_policy_enforcement",
            )
            out["stale_commit"] = scenario(
                "commit",
                lambda d: redigest(
                    ev(d, "external_judge_denial"), lambda b: b.update(commit="0" * 40)
                ),
                "external_judge_denial",
            )
            out["stale_image"] = scenario(
                "image",
                lambda d: redigest(
                    ev(d, "external_judge_denial"),
                    lambda b: b["image"].update(digest="1" * 64),
                ),
                "external_judge_denial",
            )
            out["stale_policy"] = scenario(
                "policy",
                lambda d: redigest(
                    ev(d, "external_judge_denial"), lambda b: b.update(policy_digest="2" * 64)
                ),
                "external_judge_denial",
            )
            out["undigested"] = scenario(
                "undigested",
                lambda d: edit_raw(
                    ev(d, "external_provider_denial"),
                    lambda b: b["checks"][0].update(observed="blocked "),
                ),
                "external_provider_denial",
            )
            out["no_digest"] = scenario(
                "nodigest",
                lambda d: edit_raw(
                    ev(d, "external_provider_denial"), lambda b: b.pop("body_sha256")
                ),
                "external_provider_denial",
            )
            out["raw_tampered"] = scenario(
                "rawtamper",
                lambda d: (d / "raw" / "external_provider_denial" / "probe.log").write_bytes(b"x"),
                "external_provider_denial",
            )
            out["raw_escape"] = scenario(
                "escape",
                lambda d: redigest(
                    ev(d, "external_provider_denial"),
                    lambda b: b["raw_refs"][0].update(
                        path="../clean/external_judge_denial.evidence.json"
                    ),
                ),
                "external_provider_denial",
            )
            out["garbage"] = scenario(
                "garbage",
                lambda d: ev(d, "external_provider_denial").write_text(
                    "{not json", encoding="utf-8"
                ),
                "external_provider_denial",
            )
            out["canary_no_ref"] = scenario(
                "noref",
                lambda d: redigest(
                    ev(d, "process_egress_capture"), lambda b: first(b, "canary_scan").pop("ref")
                ),
                "process_egress_capture",
            )
            out["file_status_ignored"] = scenario(
                "filestatus",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"),
                    lambda b: b["checks"][0].update(observed="wrong", status="passed"),
                ),
                "network_policy_enforcement",
            )
            out["not_run_check"] = scenario(
                "notrun",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"),
                    lambda b: b["checks"][0].update(observed="not_run", reason="probe skipped"),
                ),
                "network_policy_enforcement",
            )
            out["trimmed"] = scenario(
                "trimmed",
                lambda d: redigest(
                    ev(d, "process_egress_capture"),
                    lambda b: b.update(checks=b["checks"][:-2]),
                ),
                "process_egress_capture",
            )
            out["one_check"] = scenario(
                "onecheck",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"),
                    lambda b: b.update(checks=b["checks"][:1]),
                ),
                "network_policy_enforcement",
            )
            out["extra_check"] = scenario(
                "extra",
                lambda d: redigest(
                    ev(d, "external_judge_denial"),
                    lambda b: b["checks"].append(dict(b["checks"][0], check_id="bonus")),
                ),
                "external_judge_denial",
            )
            out["expected_rewritten"] = scenario(
                "expected",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"),
                    lambda b: b["checks"][0].update(observed="wrong", expected="wrong"),
                ),
                "network_policy_enforcement",
            )
            out["kind_rewritten"] = scenario(
                "kind",
                lambda d: redigest(
                    ev(d, "process_egress_capture"),
                    lambda b: first(b, "canary_scan").update(kind="network"),
                ),
                "process_egress_capture",
            )
            out["network_no_ref"] = scenario(
                "netnoref",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"), lambda b: b["checks"][1].pop("ref")
                ),
                "network_policy_enforcement",
            )
            out["no_raw"] = scenario(
                "noraw",
                lambda d: redigest(ev(d, "external_judge_denial"), lambda b: b.update(raw_refs=[])),
                "external_judge_denial",
            )
            out["config_digest_mismatch"] = scenario(
                "configdigest",
                lambda d: redigest(
                    ev(d, "external_judge_denial"), lambda b: b.update(config_digest="3" * 64)
                ),
                "external_judge_denial",
            )

            def swap_config(d: Path) -> None:
                cfg = d / "raw" / "external_judge_denial" / "cases.json"
                cfg.write_bytes(b"a different configuration\n")
                new = sha(cfg.read_bytes())

                def fix(b: dict[str, Any]) -> None:
                    for ref in b["raw_refs"]:
                        if ref["path"].endswith("cases.json"):
                            ref["sha256"] = new

                redigest(ev(d, "external_judge_denial"), fix)

            out["config_file_swapped"] = scenario(
                "configswap", swap_config, "external_judge_denial"
            )
            out["duplicate_check"] = scenario(
                "dupcheck",
                lambda d: redigest(
                    ev(d, "external_judge_denial"),
                    lambda b: b["checks"].append(dict(b["checks"][0])),
                ),
                "external_judge_denial",
            )
            out["duplicate"] = scenario(
                "dup",
                lambda d: shutil.copy(
                    ev(d, "external_judge_denial"), d / "copy-of-judge.evidence.json"
                ),
                "external_judge_denial",
            )

            def add_unknown(d: Path) -> None:
                shutil.copy(ev(d, "external_judge_denial"), d / "other.evidence.json")
                redigest(d / "other.evidence.json", lambda b: b.update(probe_id="unknown_probe"))

            out["unexpected"] = scenario("unexpected", add_unknown, "external_judge_denial")
            out["absolute_in_evidence"] = scenario(
                "absolute",
                lambda d: redigest(
                    ev(d, "network_policy_enforcement"),
                    lambda b: b["checks"][0].update(
                        observed="not_run", reason="no leak possible on this cluster"
                    ),
                ),
                "network_policy_enforcement",
            )

        full = mod.build_qualification_report(fixture(mod, tmp, "full"), target, root=ROOT)
        out["full"] = full["verdict"]
        out["full_not_run"] = sorted(
            p["probe_id"] for p in full["probes"] if p["status"] == "not_run"
        )
        out["full_failed_probes"] = sorted(full["failed_probes"])
        out["full_tested"] = full["tested_scope"]
        out["full_ipv6_limitation"] = any("IPv6" in x for x in full["limitations"])
        out["full_not_run_reason_listed"] = any(
            x.startswith("gpu_worker_image: not_run") for x in full["limitations"]
        )
        out["boundary"] = [
            full["boundary"]["commit"] == target.commit,
            full["boundary"]["image"]["digest"] == target.image_digest,
            full["boundary"]["image"]["definition"] == mod.IMAGE_DEFINITION,
            sorted(full["boundary"]["policy_digests"]),
        ]

        def without(key: str) -> dict[str, Any]:
            return {k: v for k, v in full.items() if k != key}

        out["validate_no_limitations"] = err(lambda: mod.validate_report(without("limitations")))
        out["validate_no_scope"] = err(lambda: mod.validate_report(without("tested_scope")))
        out["validate_no_boundary"] = err(lambda: mod.validate_report(without("boundary")))

        def with_limitation(text: str) -> str:
            return err(lambda: mod.validate_report(dict(full, limitations=[text])))

        out["validate_absolute"] = [
            with_limitation(w)
            for w in (
                "Egress is guaranteed closed",
                "no leak possible",
                "100% coverage",
                "data cannot leak",
                "leak-proof",
                "leak-free",
                "zero leakage",
                "airtight",
                "bulletproof",
                "completely safe",
                "no data can leave",
                "cannot exfiltrate",
                "no egress is possible",
            )
        ]
        out["validate_qualified_lie"] = err(
            lambda: mod.validate_report(dict(full, verdict="qualified"))
        )
        out["validate_unknown_verdict"] = err(lambda: mod.validate_report(dict(full, verdict="ok")))
        out["validate_full_ok"] = err(lambda: mod.validate_report(full))

        out["booleans"] = [
            err(lambda: mod.build_qualification_report({"verdict": True}, target, root=ROOT)),
            err(lambda: mod.build_qualification_report(tmp / "full", {"commit": True}, root=ROOT)),
            err(lambda: mod.build_qualification_report(tmp / "nope", target, root=ROOT)),
        ]
        jc, jraw, jcfg = passing(mod, "external_judge_denial")

        def w(probe: str, checks: list[Any], raw: dict[str, bytes], cfg: str) -> str:
            return err(
                lambda: mod.write_probe_evidence(tmp / "w", probe, checks, raw, cfg, root=ROOT)
            )

        no_ref = [dict(jc[0])] + jc[1:]
        no_ref[0].pop("ref")
        out["writer"] = [
            w("gpu_worker_image", jc, jraw, jcfg),
            w("nope", jc, jraw, jcfg),
            w("external_judge_denial", [], jraw, jcfg),
            w("external_judge_denial", jc[:-1], jraw, jcfg),
            w("external_judge_denial", [*jc, dict(jc[0], check_id="bonus")], jraw, jcfg),
            w("external_judge_denial", jc, jraw, "z"),
            w("external_judge_denial", jc, jraw, "4" * 64),
            w("external_judge_denial", [dict(jc[0], ref="other.bin"), *jc[1:]], jraw, jcfg),
            w("external_judge_denial", no_ref, jraw, jcfg),
            w("external_judge_denial", [dict(jc[0], observed="not_run"), *jc[1:]], jraw, jcfg),
            w("external_judge_denial", jc, {**jraw, "../x": b"1"}, jcfg),
            w("external_judge_denial", [dict(jc[0], check_id="Bad Id"), *jc[1:]], jraw, jcfg),
            w("external_judge_denial", jc, {"probe.log": b"x"}, jcfg),
            w("external_judge_denial", jc, jraw, jcfg.upper()),
            w("external_judge_denial", jc, jraw, f" {jcfg}"),
        ]
        out["writer_pins_expected"] = err(
            lambda: mod.write_probe_evidence(
                tmp / "pin",
                "external_judge_denial",
                [dict(c, kind="network", expected="whatever") for c in jc],
                jraw,
                jcfg,
                root=ROOT,
            )
        )
        pinned_body = json.loads(ev(tmp / "pin", "external_judge_denial").read_bytes())
        out["writer_pinned_values"] = sorted(
            (c["check_id"], c["kind"], c["expected"]) for c in pinned_body["checks"]
        ) == sorted(mod.PROBES["external_judge_denial"].required_checks)
        out["target"] = [
            err(lambda: mod.QualificationTarget("abc", "img", "a" * 64)),
            err(lambda: mod.QualificationTarget("a" * 40, " ", "a" * 64)),
            err(lambda: mod.QualificationTarget("a" * 40, "img", "nothex")),
        ]

        dd = tmp / "denial"
        mod.run_denial_probes(dd, root=ROOT)
        denial = mod.build_qualification_report(dd, target, root=ROOT)
        out["denial"] = [
            status_of(denial, "external_judge_denial"),
            status_of(denial, "external_provider_denial"),
        ]
        out["denial_observed"] = sorted(
            c["observed"]
            for p in denial["probes"]
            if p["probe_id"].startswith("external_")
            for c in p["checks"]
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out


EXPECTED: dict[str, Any] = {
    "clean": "qualified",
    "clean_statuses": ["passed"],
    "clean_refs_ok": [],
    "clean_ref_count": 13,
    "self_digest_limitation": True,
    "clean_has_limitations": True,
    "clean_canary": "passed",
    "refs_after_tamper": 1,
    "report_digest_tamper": 1,
    "missing": "not_qualified/missing",
    "failed": "not_qualified/failed",
    "stale_commit": "not_qualified/stale",
    "stale_image": "not_qualified/stale",
    "stale_policy": "not_qualified/stale",
    "undigested": "not_qualified/unreadable",
    "no_digest": "not_qualified/unreadable",
    "raw_tampered": "not_qualified/unreadable",
    "raw_escape": "not_qualified/unreadable",
    "garbage": "not_qualified/unreadable",
    "canary_no_ref": "not_qualified/incomplete",
    "file_status_ignored": "not_qualified/failed",
    "not_run_check": "not_qualified/incomplete",
    "duplicate": "not_qualified/failed",
    "trimmed": "not_qualified/incomplete",
    "one_check": "not_qualified/incomplete",
    "extra_check": "not_qualified/unexpected",
    "expected_rewritten": "not_qualified/failed",
    "kind_rewritten": "not_qualified/failed",
    "network_no_ref": "not_qualified/incomplete",
    "no_raw": "not_qualified/unreadable",
    "config_digest_mismatch": "not_qualified/stale",
    "config_file_swapped": "not_qualified/stale",
    "duplicate_check": "not_qualified/unreadable",
    "unexpected": "not_qualified/passed",
    "absolute_in_evidence": "AbsoluteClaimError",
    "full": "not_qualified",
    "full_not_run": sorted(k for k, v in zeq.PROBES.items() if not v.runnable),
    "full_failed_probes": sorted(k for k, v in zeq.PROBES.items() if not v.runnable),
    "full_tested": {
        "ip_families": ["ipv4"],
        "scopes": ["cluster", "process"],
        "surfaces": sorted({s for v in zeq.PROBES.values() if v.runnable for s in v.surfaces}),
    },
    "full_ipv6_limitation": True,
    "full_not_run_reason_listed": True,
    "boundary": [True, True, True, sorted(k for k, v in zeq.PROBES.items() if v.policy_modules)],
    "validate_no_limitations": "ZeroEgressReportError",
    "validate_no_scope": "ZeroEgressReportError",
    "validate_no_boundary": "ZeroEgressReportError",
    "validate_absolute": ["AbsoluteClaimError"] * 13,
    "validate_qualified_lie": "ZeroEgressReportError",
    "validate_unknown_verdict": "ZeroEgressReportError",
    "validate_full_ok": "accepted",
    "booleans": ["InvalidEvidenceError", "InvalidEvidenceError", "InvalidEvidenceError"],
    "writer": ["InvalidEvidenceError"] * 15,
    "writer_pins_expected": "accepted",
    "writer_pinned_values": True,
    "target": ["InvalidEvidenceError"] * 3,
    "denial": ["passed", "passed"],
    "denial_observed": sorted(
        [
            "admitted",
            "external_judge_upstream_external",
            "external_judge_upstream_unknown",
            "external_judge_fallback_denied",
            "external_judge_fallback_denied",
            "external_judge_admission_missing",
            "external_judge_upstream_external",
            "allowed",
            "external_provider_profile_blocked",
            "external_provider_profile_blocked",
            "external_provider_not_approved",
            "external_provider_purpose_not_approved",
        ]
    ),
}


def test_behaviour_real_module() -> None:
    real_connect = socket.socket.connect

    def no_network(*_a: object, **_k: object) -> None:
        raise AssertionError("FTF-0909 opened a network connection")

    socket.socket.connect = no_network  # type: ignore[method-assign]
    try:
        got = behaviour(zeq)
    finally:
        socket.socket.connect = real_connect  # type: ignore[method-assign]
    for key, want in EXPECTED.items():
        check("FTF-0909", f"{key}: expected {want!r}, got {got.get(key)!r}", got.get(key) == want)


def test_report_fields_and_references() -> None:
    """ACC-1 on one built report: every field the acceptance names is there and resolves."""
    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-acc-"))
    try:
        zeq.run_denial_probes(tmp)
        report = zeq.build_qualification_report(tmp, zeq.current_target())
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
        check(
            "ACC-1", "boundary commit is the checked-out HEAD", report["boundary"]["commit"] == head
        )
        check("ACC-1", "boundary image has a name", bool(report["boundary"]["image"]["name"]))
        for key in (
            "verdict",
            "boundary",
            "tested_scope",
            "probes",
            "failed_probes",
            "limitations",
        ):
            check("ACC-1", f"report has {key}", key in report)
        refs = report["raw_evidence_references"]
        check("ACC-1", "raw evidence references list every evidence file", len(refs) == 6)
        for ref in refs:
            data = (tmp / ref["path"]).read_bytes()
            check("ACC-1", f"{ref['path']} digest matches", sha(data) == ref["sha256"])
        body = {k: v for k, v in report.items() if k != "report_sha256"}
        check("ACC-1", "report_sha256 binds the body", sha(canon(body)) == report["report_sha256"])
        for p in report["probes"]:
            check(
                "ACC-1",
                f"{p['probe_id']} carries a reason unless passed",
                p["status"] == "passed" or bool(p["reasons"]),
            )
        missing = [p for p in report["probes"] if p["status"] == "missing"]
        check("ACC-1", "probes without evidence are listed as missing", len(missing) == 2)
        lines = [
            x for x in report["limitations"] if x.startswith("network_policy_enforcement: missing")
        ]
        check("ACC-1", "a missing probe appears in limitations", len(lines) == 1)
        check(
            "ACC-1",
            "no cluster probe passed: limitation says so",
            any("cluster egress is untested" in x for x in report["limitations"]),
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_incomplete_reasons_name_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-inc-"))
    try:
        checks, raw, cfg = passing(zeq, "network_policy_enforcement")
        checks[-1] = {
            "check_id": checks[-1]["check_id"],
            "observed": "not_run",
            "reason": "listener absent",
        }
        zeq.write_probe_evidence(tmp, "network_policy_enforcement", checks, raw, cfg)
        report = zeq.build_qualification_report(tmp, zeq.current_target())
        probe = next(p for p in report["probes"] if p["probe_id"] == "network_policy_enforcement")
        check(
            "NEG-1",
            "incomplete probe names its not-run check and reason",
            probe["status"] == "incomplete"
            and probe["reasons"] == ["enforcing_cloud_metadata: not_run (listener absent)"],
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_entry_point() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-cli-"))
    try:
        out = tmp / "out" / "report.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(
                ["--evidence-dir", str(tmp / "ev"), "--out", str(out), "--run-denial-probes"]
            )
        check("WIRE", "CLI exits 0 when the report is written", rc == 0)
        report = json.loads(out.read_text(encoding="utf-8"))
        check(
            "WIRE",
            "CLI report comes from the real denial probes",
            status_of(report, "external_judge_denial") == "passed",
        )
        check("WIRE", "CLI report verdict is not_qualified", report["verdict"] == "not_qualified")
        check("WIRE", "CLI prints the verdict", "verdict=not_qualified" in buf.getvalue())
        check("WIRE", "CLI prints the report digest", report["report_sha256"] in buf.getvalue())
        check(
            "WIRE", "CLI prints each probe status", "external_judge_denial=passed" in buf.getvalue()
        )
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = cli.main(
                ["--evidence-dir", str(tmp / "ev"), "--out", str(out), "--require-qualified"]
            )
        check("WIRE", "--require-qualified exits 2 when not qualified", rc2 == 2)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            rc3 = cli.main(["--evidence-dir", str(tmp / "absent"), "--out", str(tmp / "r2.json")])
        check(
            "WIRE",
            "CLI exits 1 when no report can be built",
            rc3 == 1 and not (tmp / "r2.json").exists(),
        )
        check("WIRE", "CLI says why", "zero_egress_evidence_invalid" in err_buf.getvalue())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_edges() -> None:
    """Boundaries and malformed inputs on the real module (pins the guards one by one)."""
    import os
    import platform

    E = "InvalidEvidenceError"
    T: Any = zeq.QualificationTarget
    check(
        "EDGE",
        "image name of 200 chars accepted",
        err(lambda: T("a" * 40, "i" * 200, "a" * 64)) == "accepted",
    )
    bad: Any
    for bad in ("", "i" * 201, "img ", " img", 5):
        check(
            "EDGE",
            f"image name {bad!r} refused",
            err(functools.partial(T, "a" * 40, bad, "a" * 64)) == E,
        )
    check("EDGE", "commit must be a string", err(lambda: T(None, "img", "a" * 64)) == E)
    check("EDGE", "digest must be a string", err(lambda: T("a" * 40, "img", None)) == E)

    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-edge-"))
    saved_env = {k: os.environ.get(k) for k in ("ImageOS", "ImageVersion")}
    try:
        # runtime identity, recomputed independently
        for k in saved_env:
            os.environ.pop(k, None)
        os.environ["ImageOS"] = "ubuntu24"
        name, digest = zeq.runtime_image_identity(ROOT)
        local = f"local:{platform.system().lower()}-{platform.machine()}"
        check("EDGE", "ImageOS alone is not a runner image", name == local)
        os.environ["ImageVersion"] = "20261201.1"
        name, digest = zeq.runtime_image_identity(ROOT)
        check(
            "EDGE",
            "runner image name from ImageOS+ImageVersion",
            name == "github-runner:ubuntu24-20261201.1",
        )
        exe = Path(sys.executable).resolve()
        parts = {
            "name": name,
            "python": sys.version,
            "python_executable_sha256": sha(exe.read_bytes()),
            "uv_lock_sha256": sha((ROOT / "uv.lock").read_bytes()),
        }
        check("EDGE", "image digest binds interpreter and lockfile", digest == sha(canon(parts)))
        check(
            "EDGE",
            "target commit read from git",
            err(lambda: zeq.current_target(tmp)) == "ZeroEgressReportError",
        )

        # policy digest, recomputed independently
        mods = zeq.PROBES["external_judge_denial"].policy_modules
        want = sha(canon({m: sha((ROOT / m).read_bytes()) for m in mods}))
        check(
            "EDGE",
            "policy digest binds the policy modules",
            zeq.policy_digest("external_judge_denial") == want,
        )
        for pid in ("gpu_worker_image", "nope"):
            check(
                "EDGE",
                f"policy digest refused for {pid}",
                err(functools.partial(zeq.policy_digest, pid)) == E,
            )

        # text limits and check shape
        jc, raw, cfg = passing(zeq, "external_judge_denial")

        def write(checks: list[Any], d: str = "w") -> str:
            return err(
                lambda: zeq.write_probe_evidence(tmp / d, "external_judge_denial", checks, raw, cfg)
            )

        def first_not_run(reason: Any) -> list[Any]:
            return [
                {"check_id": jc[0]["check_id"], "observed": "not_run", "reason": reason},
                *jc[1:],
            ]

        check("EDGE", "reason of 400 chars accepted", write(first_not_run("r" * 400)) == "accepted")
        check("EDGE", "reason of 401 chars refused", write(first_not_run("r" * 401)) == E)
        check("EDGE", "whitespace reason refused", write(first_not_run(" \t")) == E)
        check("EDGE", "a check must be a mapping", write(["x", *jc[1:]]) == E)
        real = jc

        # malformed evidence bodies are reported unreadable, never a crash or a pass
        target = zeq.current_target()

        def status_after(name: str, mutate: Callable[[dict[str, Any]], None]) -> str:
            d = tmp / name
            zeq.write_probe_evidence(d, "external_judge_denial", real, raw, cfg)
            redigest(ev(d, "external_judge_denial"), mutate)
            try:
                rep = zeq.build_qualification_report(d, target)
            except Exception as exc:
                return type(exc).__name__
            for p in rep["probes"] + rep["unexpected_evidence"]:
                if p.get("evidence_file") == "external_judge_denial.evidence.json":
                    return str(p["status"])
            return "absent"

        cases: dict[str, Callable[[dict[str, Any]], None]] = {
            "schema": lambda b: b.update(schema="sovra.zero_egress.probe_evidence/v0"),
            "image_str": lambda b: b.update(image="img"),
            "refs_int": lambda b: b.update(raw_refs=5),
            "no_checks": lambda b: b.update(checks=[]),
            "ref_int_path": lambda b: b["raw_refs"][0].update(path=7),
            "ref_missing_file": lambda b: b["raw_refs"][0].update(
                path="raw/external_judge_denial/gone.txt"
            ),
            "ref_dir": lambda b: b["raw_refs"][0].update(path="raw/external_judge_denial"),
        }
        for name, mutate in cases.items():
            check(
                "EDGE",
                f"malformed body {name} -> unreadable",
                status_after(name, mutate) == "unreadable",
            )
        d = tmp / "listbody"
        d.mkdir()
        (d / "x.evidence.json").write_text("[1]", encoding="utf-8")
        rep = zeq.build_qualification_report(d, target)
        check(
            "EDGE",
            "non-object body reported unreadable",
            rep["unexpected_evidence"][0]["status"] == "unreadable",
        )
        # a symlink inside the evidence dir pointing outside it does not resolve
        d = tmp / "symlink"
        zeq.write_probe_evidence(d, "external_judge_denial", real, raw, cfg)
        outside = tmp / "outside.txt"
        outside.write_bytes(b"external_judge_denial real run log\n")
        link = d / "raw" / "external_judge_denial" / "probe.log"
        link.unlink()
        link.symlink_to(outside)
        rep = zeq.build_qualification_report(d, target)
        check(
            "EDGE",
            "symlink out of the evidence dir is unreadable",
            status_of(rep, "external_judge_denial") == "unreadable",
        )

        # limitations and report digest
        full = zeq.build_qualification_report(tmp / "w", target)
        check(
            "EDGE",
            "IPv6 limitation line present",
            "IPv6 egress is untested in this report." in full["limitations"],
        )
        extra = dict(full, **{" Report_SHA256": "x"})
        check(
            "EDGE",
            "an extra key breaks the report digest",
            len(zeq.verify_report_references(extra, tmp / "w")) == 1,
        )
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)


# (label, exact old text, replacement, behaviour keys that must change)
FAULTS: list[tuple[str, str, str, tuple[str, ...]]] = [
    (
        "stale-commit-accepted",
        "    if commit != target.commit:\n",
        "    if False:\n",
        ("stale_commit",),
    ),
    (
        "stale-image-accepted",
        '    if image.get("digest") != target.image_digest:\n',
        "    if False:\n",
        ("stale_image",),
    ),
    (
        "stale-policy-accepted",
        "    if spec.policy_modules and pol != policy_digest(probe_id, root):\n",
        "    if False:\n",
        ("stale_policy",),
    ),
    (
        "body-digest-unchecked",
        "        if type(claimed) is not str or hashlib.sha256(_canonical(body)).hexdigest() != claimed:\n",
        "        if False:\n",
        ("undigested", "no_digest"),
    ),
    (
        "raw-refs-unchecked",
        '        if p is None or _sha256_file(p) != ref.get("sha256"):\n            reasons.append(',
        "        if False:\n            reasons.append(",
        ("raw_tampered", "raw_escape"),
    ),
    (
        "check-ref-not-required",
        '    if check.get("ref") not in ok_refs:\n        return "unverified"\n',
        "",
        ("canary_no_ref", "network_no_ref"),
    ),
    (
        "missing-probe-passes",
        '{**base, "status": "missing", "reasons": ["no evidence file"]}',
        '{**base, "status": "passed", "reasons": []}',
        ("missing",),
    ),
    (
        "not-run-probe-passes",
        '{**base, "status": "not_run", "reasons": [spec.not_run_reason]}',
        '{**base, "status": "passed", "reasons": []}',
        ("full", "full_not_run", "full_failed_probes"),
    ),
    (
        "verdict-ignores-probes",
        '"qualified" if len(passed) == len(PROBES) and not unexpected else "not_qualified"',
        '"qualified"',
        ("missing", "failed", "full"),
    ),
    ("unexpected-evidence-ignored", " and not unexpected else", " else", ("unexpected",)),
    (
        "duplicates-accepted",
        "        elif len(entries) > 1:\n",
        "        elif False:\n",
        ("duplicate",),
    ),
    (
        "mismatch-counts-as-pass",
        'return "passed" if check["observed"] == expected else "failed"',
        'return "passed"',
        ("failed", "file_status_ignored", "expected_rewritten"),
    ),
    (
        "file-expected-trusted",
        'return "passed" if check["observed"] == expected else "failed"',
        'return "passed" if check["observed"] == check["expected"] else "failed"',
        ("expected_rewritten",),
    ),
    (
        "pinned-kind-ignored",
        '    if check.get("kind") != kind:\n        return "failed"\n',
        "",
        ("kind_rewritten",),
    ),
    (
        "required-checks-not-enforced",
        '            check = {"check_id": cid, "kind": kind, "expected": expected, "status": "missing"}\n',
        "            continue\n",
        ("trimmed", "one_check"),
    ),
    ("extra-checks-accepted", "    elif extra:\n", "    elif False:\n", ("extra_check",)),
    (
        "empty-raw-refs-accepted",
        '    if not refs:\n        reasons.append("no raw evidence referenced")\n',
        "",
        ("no_raw",),
    ),
    (
        "config-digest-unchecked",
        '    if config is None or _sha256_file(config) != body.get("config_digest"):\n',
        "    if False:\n",
        ("config_digest_mismatch", "config_file_swapped"),
    ),
    (
        "corrupt-file-shown-missing",
        "        return named if named in PROBES else None, {\n",
        "        return None, {\n",
        ("garbage",),
    ),
    (
        "duplicate-check-ids-accepted",
        '        if check["check_id"] in by_id:\n',
        "        if False:\n",
        ("duplicate_check",),
    ),
    (
        "writer-takes-caller-expected",
        '        check["kind"], check["expected"] = pinned[check["check_id"]]\n',
        "",
        ("writer_pinned_values",),
    ),
    (
        "writer-accepts-partial-sets",
        '    if sorted(c["check_id"] for c in validated) != sorted(pinned):\n',
        "    if False:\n",
        ("writer",),
    ),
    ("self-digest-limitation-dropped", "not signatures", "integrity", ("self_digest_limitation",)),
    (
        "absolute-wording-allowed",
        "        if _ABSOLUTE.search(text):\n",
        "        if False:\n",
        ("absolute_in_evidence", "validate_absolute"),
    ),
    (
        "limitations-optional",
        '    if not report.get("limitations"):\n',
        "    if False:\n",
        ("validate_no_limitations",),
    ),
    (
        "qualified-over-failed-probe",
        '    if report.get("verdict") == "qualified" and (\n',
        "    if False and (\n",
        ("validate_qualified_lie",),
    ),
    (
        "not-run-check-passes",
        '    if check["observed"] == "not_run":\n        return "not_run"\n',
        "",
        ("not_run_check",),
    ),
    (
        "builder-accepts-any-target",
        "    if not isinstance(target, QualificationTarget):\n",
        "    if False:\n",
        ("booleans",),
    ),
]


def _load_copy(source: str, name: str) -> ModuleType:
    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-fault-"))
    path = tmp / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    shutil.rmtree(tmp, ignore_errors=True)
    return module


def test_fault_injection() -> None:
    original = MODULE.read_text(encoding="utf-8")
    baseline = behaviour(_load_copy(original, "zeq_baseline"))
    check("FAULT", "an unmodified copy behaves like the real module", baseline == behaviour(zeq))
    for i, (label, old, new, keys) in enumerate(FAULTS):
        if original.count(old) != 1:
            check("FAULT", f"{label}: target text found exactly once", False)
            continue
        try:
            got = behaviour(_load_copy(original.replace(old, new), f"zeq_fault_{i}"))
        except Exception as exc:  # a crash is also a visible change
            got = {k: f"crash:{type(exc).__name__}" for k in keys}
        changed = [k for k in keys if got.get(k) != baseline.get(k)]
        check("FAULT", f"{label}: RED on {list(keys)} (changed: {changed})", changed == list(keys))
        print(f"fault {label}: {'RED' if changed == list(keys) else 'SURVIVED'} on {changed}")
    check("FAULT", "module file untouched", MODULE.read_text(encoding="utf-8") == original)


def test_unenforced_private_boundary_is_never_qualified() -> None:
    """FTF-H027-P4b: with SOVRA_PRIVATE_BOUNDARY unset, even a report whose every other
    probe passed lists `private_boundary_enforced` as not_run with the unset reason, and
    the verdict is not `qualified`."""
    import os

    saved = os.environ.pop("SOVRA_PRIVATE_BOUNDARY", None)
    tmp = Path(tempfile.mkdtemp(prefix="ftf0909-boundary-"))
    try:
        report = zeq.build_qualification_report(
            fixture(zeq, tmp, "full"), zeq.current_target(ROOT), root=ROOT
        )
        probe = next(p for p in report["probes"] if p["probe_id"] == "private_boundary_enforced")
        check(
            "FTF-0909",
            "an unenforced private boundary is a not_run probe with the unset reason",
            probe["status"] == "not_run"
            and probe["reasons"]
            == ["private boundary not enforced: SOVRA_PRIVATE_BOUNDARY is unset"]
            and "identity" in probe["surfaces"],
        )
        check(
            "FTF-0909",
            "an unenforced private boundary is never qualified",
            report["verdict"] != "qualified",
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if saved is not None:
            os.environ["SOVRA_PRIVATE_BOUNDARY"] = saved


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"FTF-0909 zero-egress qualification report tests: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print("FTF-0909 zero-egress qualification report tests: all checks passed")
    sys.exit(0)


if __name__ == "__main__":
    main()
