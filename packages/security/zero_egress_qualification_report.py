"""FTF-0909 -- Zero-egress qualification report (Section 11-12, 65, 66, 70, 77, 81).

The report is BUILT FROM EVIDENCE FILES, never asserted. Each certified probe writes one
evidence file through `write_probe_evidence` while it runs:

* ``network_policy_enforcement`` -- FTF-0902's kind + Calico run
  (tests/integration/test_ftf_0902_network_policy_enforcement.py), cluster scope, IPv4.
* ``process_egress_capture`` -- FTF-0906's loopback-socket run
  (tests/integration/test_ftf_0906_egress_verification.py), process scope, with the
  FTF-0904/0905 canary scans of the application log, error path and artifact.
* ``external_judge_denial`` / ``external_provider_denial`` -- `run_denial_probes` below
  calls the real FTF-0907 / FTF-0908 decision functions and records the code each returns.

The writer, not the caller, fills the binding fields (commit, runtime image identity and the
policy digest of the modules the probe exercised), and digests the body. Check outcomes are
recorded as ``expected`` and ``observed`` values; the report computes each status itself, so a
file cannot carry a ready-made "passed".

`build_qualification_report` reads a directory of evidence and fails closed: the verdict is
``qualified`` only when every probe in `PROBES` is present, readable, digested, bound to the
exact commit, image and current policy digest being reported, and every one of its checks
passed with every canary result backed by a resolvable raw scan reference. Probes that cannot
run where the report is built (`PROBES[...].runnable` is False) stay in the report as
``not_run`` with their reason, which keeps the verdict ``not_qualified``. The report always
carries its limitations and the exact scope that was tested; absolute wording is refused.

No network access, no new dependency, no schema change: the report is a JSON file.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "EVIDENCE_SCHEMA",
    "REPORT_SCHEMA",
    "PROBES",
    "ProbeSpec",
    "QualificationTarget",
    "ZeroEgressReportError",
    "AbsoluteClaimError",
    "InvalidEvidenceError",
    "current_target",
    "runtime_image_identity",
    "policy_digest",
    "write_probe_evidence",
    "build_qualification_report",
    "validate_report",
    "verify_report_references",
    "run_denial_probes",
]

EVIDENCE_SCHEMA = "sovra.zero_egress.probe_evidence/v1"
REPORT_SCHEMA = "sovra.zero_egress.qualification_report/v1"
ROOT = Path(__file__).resolve().parent.parent.parent
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ID = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,119}$")
_CHECK_KINDS = ("network", "denial", "canary_scan", "fault_detection")
_MAX_CHECKS = 200
# Absolute claims a qualification report may never make (Section 12: no single test proves
# absence of leakage).
_ABSOLUTE = re.compile(
    r"guarantee|no[ -]?leak(?:s|age)?[ -]?(?:is |are )?possible|cannot leak|can ?not leak|"
    r"never leaks?|leak[- ]?proof|impossible to leak|100 ?%|zero[- ]risk|fully secure|"
    r"completely secure|absolutely",
    re.IGNORECASE,
)


class ZeroEgressReportError(Exception):
    code = "zero_egress_report_error"


class InvalidEvidenceError(ZeroEgressReportError):
    code = "zero_egress_evidence_invalid"


class AbsoluteClaimError(ZeroEgressReportError):
    code = "zero_egress_absolute_claim"


@dataclass(frozen=True)
class ProbeSpec:
    source_task: str
    scope: str
    ip_families: tuple[str, ...]
    surfaces: tuple[str, ...]
    policy_modules: tuple[str, ...]
    runnable: bool
    not_run_reason: str = ""


PROBES: dict[str, ProbeSpec] = {
    "network_policy_enforcement": ProbeSpec(
        "FTF-0902",
        "cluster",
        ("ipv4",),
        ("pod_egress",),
        ("packages/security/network_policy_templates.py",),
        True,
    ),
    "process_egress_capture": ProbeSpec(
        "FTF-0906",
        "process",
        ("ipv4",),
        ("data", "application_log", "error_path", "artifact"),
        (
            "packages/security/egress_capture_verification.py",
            "packages/security/outbound_guard.py",
            "packages/security/url_policy.py",
            "packages/security/canary_secret_generator.py",
        ),
        True,
    ),
    "external_judge_denial": ProbeSpec(
        "FTF-0907",
        "process",
        (),
        ("judge",),
        (
            "packages/security/external_judge_denial.py",
            "packages/security/security_profile_enforcement.py",
        ),
        True,
    ),
    "external_provider_denial": ProbeSpec(
        "FTF-0908",
        "process",
        (),
        ("model", "serving"),
        (
            "packages/security/external_provider_denial.py",
            "packages/security/security_profile_enforcement.py",
        ),
        True,
    ),
    "cluster_ipv6_and_dns_egress": ProbeSpec(
        "FTF-H027-P3",
        "cluster",
        ("ipv6",),
        ("pod_egress", "dns"),
        (),
        False,
        "cluster-scope IPv6 and DNS-tunnel probes are FTF-H027-P3 work and do not exist yet",
    ),
    "cluster_cloud_metadata": ProbeSpec(
        "FTF-H027-P3",
        "cluster",
        ("ipv4",),
        ("cloud_metadata",),
        (),
        False,
        "a real cloud metadata service exists only on a cloud node, not on a CI kind cluster",
    ),
    "workflow_history_canary_scan": ProbeSpec(
        "FTF-0906",
        "process",
        (),
        ("workflow_history",),
        (),
        False,
        "no Temporal workflow history exists to scan yet (FTF-0906 reports it not exercised)",
    ),
    "gpu_worker_image": ProbeSpec(
        "FTF-H027-P3",
        "cluster",
        ("ipv4", "ipv6"),
        ("model", "serving"),
        (),
        False,
        "the training/serving worker images need a GPU node, which CI does not have",
    ),
    "live_gateway_upstream": ProbeSpec(
        "FTF-0617",
        "process",
        ("ipv4",),
        ("judge", "serving"),
        (),
        False,
        "probing the owner's LiteLLM gateway upstreams needs the owner's gateway key",
    ),
}

BASE_LIMITATIONS: tuple[str, ...] = (
    "This report covers only the probes, scopes, address families and surfaces listed in it, "
    "at the commit, image and policy digests it names; any other configuration is untested.",
    "Section 12: encrypted traffic can hide content, so packet capture is combined with "
    "enforcement decisions, destination-side observation and plaintext inspection at "
    "controlled endpoints; a passing probe reduces risk, it does not prove absence of leakage.",
    "Canary scans detect only the planted markers in the stores that were scanned; data "
    "that never carried a marker, or a store that was not scanned, is not covered.",
    "Process-scope probes exercise one process's outbound guard on loopback addresses; "
    "they say nothing about other processes, sidecars or the host network.",
)


@dataclass(frozen=True)
class QualificationTarget:
    commit: str
    image_name: str
    image_digest: str

    def __post_init__(self) -> None:
        if type(self.commit) is not str or re.fullmatch(r"[0-9a-f]{40}", self.commit) is None:
            raise InvalidEvidenceError("target commit must be a 40-character git sha")
        if type(self.image_name) is not str or not self.image_name.strip():
            raise InvalidEvidenceError("target image name is required")
        if type(self.image_digest) is not str or _HEX64.fullmatch(self.image_digest) is None:
            raise InvalidEvidenceError("target image digest must be a sha256 hex digest")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _git_head(root: Path) -> str:
    sha = os.environ.get("GITHUB_SHA", "")
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ZeroEgressReportError("cannot read the git commit being qualified") from exc
    # The checked-out tree is what the probes import; GITHUB_SHA is only a cross-check.
    if sha and sha != out:
        print(f"note: GITHUB_SHA {sha[:12]} differs from checked-out HEAD {out[:12]}")
    return out


@functools.lru_cache(maxsize=8)
def _executable_sha256(path: str) -> str:
    return _sha256_file(Path(path))


def runtime_image_identity(root: Path = ROOT) -> tuple[str, str]:
    """(name, digest) of the runtime the probes run in: the CI runner image when GitHub sets
    it, the interpreter binary and the locked dependency set. Recomputed, never supplied."""
    image_os = os.environ.get("ImageOS", "")
    image_version = os.environ.get("ImageVersion", "")
    name = (
        f"github-runner:{image_os}-{image_version}"
        if image_os and image_version
        else f"local:{platform.system().lower()}-{platform.machine()}"
    )
    lock = root / "uv.lock"
    parts = {
        "name": name,
        "python": sys.version,
        "python_executable_sha256": _executable_sha256(str(Path(sys.executable).resolve())),
        "uv_lock_sha256": _sha256_file(lock) if lock.is_file() else "absent",
    }
    return name, hashlib.sha256(_canonical(parts)).hexdigest()


def current_target(root: Path = ROOT) -> QualificationTarget:
    name, digest = runtime_image_identity(root)
    return QualificationTarget(_git_head(root), name, digest)


def policy_digest(probe_id: str, root: Path = ROOT) -> str:
    """Digest of the policy/enforcement modules a probe exercised, read from `root` now."""
    spec = PROBES.get(probe_id)
    if spec is None or not spec.policy_modules:
        raise InvalidEvidenceError(f"no policy modules declared for probe {probe_id!r}")
    files = {rel: _sha256_file(root / rel) for rel in spec.policy_modules}
    return hashlib.sha256(_canonical(files)).hexdigest()


def _text(value: object, what: str, limit: int = 400) -> str:
    if type(value) is not str or not value.strip() or len(value) > limit:
        raise InvalidEvidenceError(f"{what} must be a non-empty string of at most {limit} chars")
    return value


def _validate_check(check: object) -> dict[str, Any]:
    if not isinstance(check, Mapping):
        raise InvalidEvidenceError("every check must be a mapping")
    out: dict[str, Any] = {
        "check_id": _text(check.get("check_id"), "check_id", 120),
        "kind": check.get("kind"),
        "expected": _text(check.get("expected"), "expected", 120),
        "observed": _text(check.get("observed"), "observed", 120),
    }
    if out["kind"] not in _CHECK_KINDS:
        raise InvalidEvidenceError(f"check kind must be one of {_CHECK_KINDS}")
    if _ID.fullmatch(out["check_id"]) is None:
        raise InvalidEvidenceError("check_id must be a lowercase identifier")
    if out["observed"] == "not_run":
        out["reason"] = _text(check.get("reason"), "a not_run check's reason")
    elif check.get("reason") is not None:
        out["reason"] = _text(check.get("reason"), "reason")
    if check.get("scan_ref") is not None:
        out["scan_ref"] = _text(check.get("scan_ref"), "scan_ref", 200)
    return out


def write_probe_evidence(
    out_dir: Path,
    probe_id: str,
    checks: Sequence[Mapping[str, Any]],
    raw_files: Mapping[str, bytes],
    config_digest: str,
    subject: Mapping[str, str] | None = None,
    root: Path = ROOT,
) -> Path:
    """Write one probe's evidence. `raw_files` are the real bytes the probe observed or
    scanned (logs, rendered policy, scanned store contents); each is stored under
    ``raw/<probe_id>/`` and referenced by path and sha256. A ``canary_scan`` check must name
    the raw file it scanned in ``scan_ref``."""
    spec = PROBES.get(probe_id)
    if spec is None or not spec.runnable:
        raise InvalidEvidenceError(f"{probe_id!r} is not a runnable probe")
    if not checks or len(checks) > _MAX_CHECKS:
        raise InvalidEvidenceError(f"a probe records 1..{_MAX_CHECKS} checks")
    if type(config_digest) is not str or _HEX64.fullmatch(config_digest) is None:
        raise InvalidEvidenceError("config_digest must be a sha256 hex digest")
    out_dir = Path(out_dir)
    raw_dir = out_dir / "raw" / probe_id
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_refs = []
    for name, data in sorted(raw_files.items()):
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name) is None or type(data) is not bytes:
            raise InvalidEvidenceError("raw file names are plain file names with bytes content")
        path = raw_dir / name
        path.write_bytes(data)
        raw_refs.append(
            {"path": path.relative_to(out_dir).as_posix(), "sha256": _sha256_file(path)}
        )
    ref_paths = {r["path"] for r in raw_refs}
    validated = [_validate_check(c) for c in checks]
    for check in validated:
        if "scan_ref" in check:
            check["scan_ref"] = f"raw/{probe_id}/{check['scan_ref']}"
            if check["scan_ref"] not in ref_paths:
                raise InvalidEvidenceError("scan_ref must name one of this probe's raw files")
    target = current_target(root)
    body = {
        "schema": EVIDENCE_SCHEMA,
        "evidence_id": str(uuid.uuid4()),
        "probe_id": probe_id,
        "source_task": spec.source_task,
        "commit": target.commit,
        "image": {"name": target.image_name, "digest": target.image_digest},
        "policy_digest": policy_digest(probe_id, root),
        "config_digest": config_digest,
        "subject": {str(k): str(v)[:200] for k, v in (subject or {}).items()},
        "checks": validated,
        "raw_refs": raw_refs,
    }
    body["body_sha256"] = hashlib.sha256(_canonical(body)).hexdigest()
    path = out_dir / f"{probe_id}.evidence.json"
    path.write_bytes(json.dumps(body, indent=2, sort_keys=True).encode() + b"\n")
    return path


def _resolve(evidence_dir: Path, rel: object) -> Path | None:
    if type(rel) is not str or rel.startswith("/") or ".." in Path(rel).parts:
        return None
    path = (evidence_dir / rel).resolve()
    if evidence_dir.resolve() not in path.parents or not path.is_file():
        return None
    return path


def _check_status(check: Mapping[str, Any], ok_refs: set[str]) -> str:
    if check["observed"] == "not_run":
        return "not_run"
    if check["kind"] == "canary_scan" and check.get("scan_ref") not in ok_refs:
        return "unverified"
    return "passed" if check["observed"] == check["expected"] else "failed"


def _load_probe(
    path: Path, evidence_dir: Path, target: QualificationTarget, root: Path
) -> tuple[str | None, dict[str, Any]]:
    """(probe_id or None, probe entry). Never raises for bad evidence: it is reported."""
    entry: dict[str, Any] = {"evidence_file": path.relative_to(evidence_dir).as_posix()}
    try:
        body = json.loads(path.read_bytes())
        if not isinstance(body, dict) or body.get("schema") != EVIDENCE_SCHEMA:
            raise ValueError("not a probe evidence file")
        claimed = body.pop("body_sha256", None)
        if type(claimed) is not str or hashlib.sha256(_canonical(body)).hexdigest() != claimed:
            return body.get("probe_id") if isinstance(body.get("probe_id"), str) else None, {
                **entry,
                "status": "unreadable",
                "reasons": ["evidence body digest missing or does not match"],
            }
        probe_id = body["probe_id"]
        checks = [_validate_check(c) for c in body["checks"]]
        refs = body["raw_refs"]
        commit, image, pol = body["commit"], body["image"], body["policy_digest"]
        if not isinstance(refs, list) or not isinstance(image, dict) or not checks:
            raise ValueError("malformed evidence body")
    except (OSError, ValueError, KeyError, TypeError, InvalidEvidenceError) as exc:
        return None, {**entry, "status": "unreadable", "reasons": [f"unreadable: {exc}"[:300]]}

    reasons: list[str] = []
    ok_refs: set[str] = set()
    for ref in refs:
        p = _resolve(evidence_dir, ref.get("path") if isinstance(ref, dict) else None)
        if p is None or _sha256_file(p) != ref.get("sha256"):
            reasons.append(f"raw evidence reference does not resolve or digest differs: {ref}")
        else:
            ok_refs.add(ref["path"])
    entry.update(
        commit=commit,
        image=image,
        policy_digest=pol,
        config_digest=body.get("config_digest"),
        subject=body.get("subject", {}),
    )
    if reasons:
        return probe_id, {**entry, "status": "unreadable", "reasons": reasons, "checks": []}

    if commit != target.commit:
        reasons.append("evidence commit differs from the commit being reported")
    if image.get("digest") != target.image_digest:
        reasons.append("evidence image digest differs from the image being reported")
    spec = PROBES.get(probe_id)
    if spec is not None and spec.policy_modules and pol != policy_digest(probe_id, root):
        reasons.append("evidence policy digest differs from the current policy modules")
    statuses = []
    for check in checks:
        check["status"] = _check_status(check, ok_refs)
        statuses.append(check["status"])
    entry["checks"] = checks
    if reasons:
        status = "stale"
    elif "failed" in statuses:
        status = "failed"
    elif "not_run" in statuses or "unverified" in statuses:
        status = "incomplete"
    else:
        status = "passed"
    reasons += [
        f"{c['check_id']}: {c['status']}" + (f" ({c['reason']})" if "reason" in c else "")
        for c in checks
        if c["status"] != "passed"
    ]
    return probe_id, {**entry, "status": status, "reasons": reasons}


def build_qualification_report(
    evidence_dir: Path, target: QualificationTarget, root: Path = ROOT
) -> dict[str, Any]:
    """Build the report from the evidence files in `evidence_dir` (see module docstring)."""
    if not isinstance(evidence_dir, str | Path):
        raise InvalidEvidenceError("evidence_dir must be a directory path")
    if not isinstance(target, QualificationTarget):
        raise InvalidEvidenceError("target must be a QualificationTarget")
    evidence_dir = Path(evidence_dir)
    if not evidence_dir.is_dir():
        raise InvalidEvidenceError("evidence directory does not exist")
    found: dict[str, list[dict[str, Any]]] = {}
    unexpected: list[dict[str, Any]] = []
    for path in sorted(evidence_dir.glob("*.evidence.json")):
        probe_id, entry = _load_probe(path, evidence_dir, target, root)
        if probe_id in PROBES and PROBES[probe_id].runnable:
            found.setdefault(probe_id, []).append(entry)
        else:
            unexpected.append({"probe_id": probe_id, **entry})

    probes: list[dict[str, Any]] = []
    for probe_id, spec in PROBES.items():
        base = {
            "probe_id": probe_id,
            "source_task": spec.source_task,
            "scope": spec.scope,
            "ip_families": list(spec.ip_families),
            "surfaces": list(spec.surfaces),
        }
        entries = found.get(probe_id, [])
        if not spec.runnable:
            probes.append({**base, "status": "not_run", "reasons": [spec.not_run_reason]})
        elif not entries:
            probes.append({**base, "status": "missing", "reasons": ["no evidence file"]})
        elif len(entries) > 1:
            probes.append({**base, "status": "failed", "reasons": ["more than one evidence file"]})
        else:
            probes.append({**base, **entries[0]})

    passed = [p for p in probes if p["status"] == "passed"]
    verdict = "qualified" if len(passed) == len(PROBES) and not unexpected else "not_qualified"
    tested: dict[str, list[str]] = {
        "scopes": sorted({p["scope"] for p in passed}),
        "ip_families": sorted({f for p in passed for f in p["ip_families"]}),
        "surfaces": sorted({s for p in passed for s in p["surfaces"]}),
    }
    untested = [
        {"probe_id": p["probe_id"], "status": p["status"], "reasons": p["reasons"]}
        for p in probes
        if p["status"] != "passed"
    ]
    limitations = list(BASE_LIMITATIONS)
    if "cluster" not in tested["scopes"]:
        limitations.append("No cluster-scope probe passed: cluster egress is untested.")
    if "ipv6" not in tested["ip_families"]:
        limitations.append("IPv6 egress is untested in this report.")
    for p in untested:
        limitations.append(f"{p['probe_id']}: {p['status']} -- {'; '.join(p['reasons'])}"[:400])
    raw_refs = [
        {"path": f.relative_to(evidence_dir).as_posix(), "sha256": _sha256_file(f)}
        for f in sorted(evidence_dir.rglob("*"))
        if f.is_file()
    ]
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "verdict": verdict,
        "boundary": {
            "commit": target.commit,
            "image": {"name": target.image_name, "digest": target.image_digest},
            "policy_digests": {
                pid: policy_digest(pid, root) for pid, s in PROBES.items() if s.policy_modules
            },
        },
        "tested_scope": tested,
        "probes": probes,
        "failed_probes": [p["probe_id"] for p in probes if p["status"] != "passed"],
        "unexpected_evidence": unexpected,
        "limitations": limitations,
        "raw_evidence_references": raw_refs,
    }
    report["report_sha256"] = hashlib.sha256(_canonical(report)).hexdigest()
    validate_report(report)
    return report


def _strings(obj: object) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, Mapping):
        return [s for k, v in obj.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(obj, list | tuple):
        return [s for v in obj for s in _strings(v)]
    return []


def validate_report(report: Mapping[str, Any]) -> None:
    """Refuse a report that claims more than its evidence: absolute wording, missing
    limitations or tested scope, or a ``qualified`` verdict with any probe not passed."""
    for text in _strings(report):
        if _ABSOLUTE.search(text):
            raise AbsoluteClaimError("a qualification report never makes an absolute claim")
    if not report.get("limitations"):
        raise ZeroEgressReportError("a qualification report always lists its limitations")
    if not isinstance(report.get("tested_scope"), Mapping) or not report.get("boundary"):
        raise ZeroEgressReportError("a qualification report always states what it tested")
    probes = report.get("probes") or []
    if report.get("verdict") == "qualified" and (
        {p.get("probe_id") for p in probes} != set(PROBES)
        or any(p.get("status") != "passed" for p in probes)
        or report.get("unexpected_evidence")
    ):
        raise ZeroEgressReportError("qualified requires every probe to have passed")
    if report.get("verdict") not in ("qualified", "not_qualified"):
        raise ZeroEgressReportError("unknown verdict")


def verify_report_references(report: Mapping[str, Any], evidence_dir: Path) -> list[str]:
    """Re-hash every raw evidence reference; return the ones that no longer match."""
    problems = []
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    if hashlib.sha256(_canonical(body)).hexdigest() != report.get("report_sha256"):
        problems.append("report_sha256 does not match the report body")
    for ref in report.get("raw_evidence_references", []):
        p = _resolve(Path(evidence_dir), ref.get("path"))
        if p is None or _sha256_file(p) != ref.get("sha256"):
            problems.append(f"{ref.get('path')}: missing or digest differs")
    return problems


# --- FTF-0907 / FTF-0908 denial probes (real decision functions, no network) --------------


def _code(fn: Callable[[], object], ok: str) -> str:
    try:
        fn()
    except Exception as exc:  # the code of a typed denial; anything else is recorded as-is
        return str(getattr(exc, "code", type(exc).__name__))
    return ok


def run_denial_probes(out_dir: Path, root: Path = ROOT) -> list[Path]:
    """Call the real FTF-0907 and FTF-0908 decision functions on a fixed matrix and write
    what each returned as evidence (raw call log included)."""
    from packages.security.external_judge_denial import (
        FallbackAlias,
        JudgeRoute,
        ProfilesInForce,
        admit_judge_route,
        check_judge_request,
    )
    from packages.security.external_provider_denial import (
        ExternalProviderRequest,
        ProviderApproval,
        authorize_external_provider,
    )
    from packages.security.security_profile_enforcement import Destination

    internal, external = Destination("internal"), Destination("external", "ext-judge")
    zero = ProfilesInForce("zero_egress", "zero_egress")

    def route(upstream: Destination | None, fallbacks: tuple = (), enumerated: bool = True):
        return JudgeRoute("judge-probe", upstream, fallbacks, enumerated)

    judge_cases = [
        ("admit_internal_upstream", "admitted", lambda: admit_judge_route(route(internal), zero)),
        (
            "deny_external_upstream",
            "external_judge_upstream_external",
            lambda: admit_judge_route(route(external), zero),
        ),
        (
            "deny_unknown_upstream",
            "external_judge_upstream_unknown",
            lambda: admit_judge_route(route(None), zero),
        ),
        (
            "deny_external_fallback",
            "external_judge_fallback_denied",
            lambda: admit_judge_route(route(internal, (FallbackAlias("fb", external),)), zero),
        ),
        (
            "deny_unenumerated_fallbacks",
            "external_judge_fallback_denied",
            lambda: admit_judge_route(route(internal, (), False), zero),
        ),
        (
            "deny_request_without_admission",
            "external_judge_admission_missing",
            lambda: check_judge_request(None, route(internal), zero),
        ),
        (
            "deny_weaker_project_setting",
            "external_judge_upstream_external",
            lambda: admit_judge_route(route(external), ProfilesInForce("zero_egress", "standard")),
        ),
    ]
    full = ProviderApproval(
        provider="managed-x",
        purposes=frozenset({"inference"}),
        approved_by="probe-approver",
        account="acct-1",
        region="region-1",
        retention_terms="r",
        training_terms="t",
        inference_terms="i",
        applicable_agreement="a",
        subprocessors="s",
        deletion_behaviour="d",
    )

    def req(purpose: str, org: str, project: str) -> ExternalProviderRequest:
        return ExternalProviderRequest(
            "managed-x", purpose, org, project, None, "private cloud account", "acct-1", "region-1"
        )

    provider_cases = [
        (
            "allow_standard_with_full_approval",
            "allowed",
            lambda: authorize_external_provider(req("inference", "standard", "standard"), full),
        ),
        (
            "deny_zero_egress_even_with_approval",
            "external_provider_profile_blocked",
            lambda: authorize_external_provider(
                req("inference", "zero_egress", "zero_egress"), full
            ),
        ),
        (
            "deny_air_gapped_training",
            "external_provider_profile_blocked",
            lambda: authorize_external_provider(req("training", "air_gapped", "standard"), full),
        ),
        (
            "deny_standard_without_approval",
            "external_provider_not_approved",
            lambda: authorize_external_provider(req("inference", "standard", "standard")),
        ),
        (
            "deny_inference_approval_for_training",
            "external_provider_purpose_not_approved",
            lambda: authorize_external_provider(req("training", "standard", "standard"), full),
        ),
    ]
    paths = []
    for probe_id, cases, ok in (
        ("external_judge_denial", judge_cases, "admitted"),
        ("external_provider_denial", provider_cases, "allowed"),
    ):
        checks, log = [], []
        for check_id, expected, fn in cases:
            observed = _code(fn, ok)
            checks.append(
                {"check_id": check_id, "kind": "denial", "expected": expected, "observed": observed}
            )
            log.append({"check_id": check_id, "observed": observed})
        raw = b"\n".join(_canonical(line) for line in log) + b"\n"
        config = hashlib.sha256(_canonical([c[0] for c in cases])).hexdigest()
        paths.append(
            write_probe_evidence(out_dir, probe_id, checks, {"calls.jsonl": raw}, config, root=root)
        )
    return paths
