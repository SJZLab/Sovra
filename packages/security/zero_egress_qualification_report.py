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

import dataclasses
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
    "BuildCommitRecordError",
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
# Absolute claims a qualification report may never make (Section 12: no single test proves
# absence of leakage).
_ABSOLUTE = re.compile(
    r"guarantee|no[ -]?leak(?:s|age)?[ -]?(?:is |are )?possible|cannot leak|can ?not leak|"
    r"never leaks?|leak[- ]?(?:proof|free|tight)|impossible to leak|100 ?%|zero[- ]risk|"
    r"(?:fully|completely|totally|perfectly) (?:secure|safe|sealed|isolated)|absolutely|"
    r"(?:zero|no) (?:data )?leakage|air[- ]?tight|bullet[- ]?proof|"
    r"no (?:data|traffic|byte|bytes|egress) (?:can|could|will|is able to) (?:leave|escape|exit)|"
    r"(?:cannot|can ?not|never) (?:exfiltrate|escape|egress)|no egress (?:is )?possible",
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
    # (check_id, kind, expected): the checks a probe's evidence MUST contain, with their
    # pinned kind and expected value. The writer copies kind/expected from here; the report
    # ignores whatever a file claims for them.
    required_checks: tuple[tuple[str, str, str], ...] = ()
    # The raw file whose sha256 is the probe's config_digest (the configuration tested).
    config_file: str = ""
    # FTF-H027-P3c-2: not runnable where the report is built, but a deployment may collect its
    # evidence (`python -m app.services.private_boundary_evidence`); a file that is present is
    # judged like any other, and none leaves the probe `not_run` with its reason.
    collectible: bool = False


# FTF-H027-P3c-2: the per-deployment private-boundary evidence. Fixed checks: the manifest the
# evidence is bound to; for every surface one refused dial that reached nothing and every
# declared destination reached; and the deployment's resolver answering no undeclared name.
BOUNDARY_PROBE = "private_boundary_enforced"
BOUNDARY_MANIFEST_RAW = "boundary-manifest"
BOUNDARY_EVIDENCE_SURFACES: tuple[str, ...] = (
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
ROUTED_KIND = "boundary_routed"
REFUSAL_KIND = "boundary_refusal"
# FTF-H027-F10: the blocked-egress counters. Each egress surface's refused dial must add exactly
# one count to the boundary's own counter for that surface (`browser` is ingress, not counted).
COUNTER_KIND = "boundary_counter"
COUNTED = "counted"
NONE_DECLARED = "none_declared"
# The boundary function every caller of a surface goes through, which the collector dials: a
# check's kind names it, so the evidence says what was exercised. (`browser` is ingress: the
# API's start check.) That product code reaches its destinations only through these functions
# is a separate proof (the FTF-H027-P4c-B sweep); the evidence shows that these functions
# enforce this deployment's manifest. Neither alone is the claim.
BOUNDARY_ENTRY_FUNCTIONS: Mapping[str, str] = {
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


def _boundary_required_checks() -> tuple[tuple[str, str, str], ...]:
    checks: list[tuple[str, str, str]] = [("manifest_bound", "boundary_binding", "bound")]
    for surface in BOUNDARY_EVIDENCE_SURFACES:
        function = BOUNDARY_ENTRY_FUNCTIONS[surface]
        checks.append((f"{surface}_refused", f"{REFUSAL_KIND}:{function}", "refused_no_connection"))
        checks.append((f"{surface}_routed", f"{ROUTED_KIND}:{function}", "all_declared_reached"))
    checks.append(("blocked_egress_counted", COUNTER_KIND, COUNTED))
    checks.append(("dns_forwarding_closed", "dns", "no_answer"))
    return tuple(checks)


def routed_observation_passes(observed: object) -> bool:
    """A `<surface>_routed` observation: `none_declared`, or `<reached>/<declared>` with every
    declared destination reached (at least one)."""
    if observed == NONE_DECLARED:
        return True
    match = re.fullmatch(r"([1-9][0-9]{0,3})/([1-9][0-9]{0,3})", str(observed))
    return match is not None and match.group(1) == match.group(2)


def _boundary_binding_reasons(subject: object) -> list[str]:
    """Why private-boundary evidence is not bound to the boundary enforced where the report is
    built: the manifest `SOVRA_PRIVATE_BOUNDARY` names must load and carry the evidence's
    boundary id and digest. Empty when it is bound."""
    path = os.environ.get("SOVRA_PRIVATE_BOUNDARY")
    if path is None:
        return ["private boundary evidence, but no boundary is enforced where the report is built"]
    from packages.security.privacy_boundary import PrivacyBoundaryError, load_private_boundary

    try:
        boundary = load_private_boundary(path)
    except PrivacyBoundaryError:
        return ["the private boundary manifest where the report is built does not load"]
    bound = subject if isinstance(subject, dict) else {}
    if (
        bound.get("boundary_id") != boundary.boundary_id
        or bound.get("boundary_digest") != boundary.digest
    ):
        return ["evidence is bound to another private boundary (id or digest differs)"]
    return []


PROBES: dict[str, ProbeSpec] = {
    "network_policy_enforcement": ProbeSpec(
        "FTF-0902",
        "cluster",
        ("ipv4",),
        ("pod_egress",),
        ("packages/security/network_policy_templates.py",),
        True,
        required_checks=(
            ("baseline_denied_reachable_without_enforcement", "network", "reachable"),
            ("enforcing_allowed_endpoint", "network", "reachable"),
            ("enforcing_denied_endpoint", "network", "blocked"),
            ("enforcing_dns_carve_out", "network", "resolves"),
            ("enforcing_cloud_metadata", "network", "blocked"),
        ),
        config_file="enforcing-networkpolicy.yaml",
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
        required_checks=(
            ("flow_a", "network", "passed"),
            ("flow_b", "network", "passed"),
            ("flow_c", "network", "passed"),
            ("flow_d", "network", "passed"),
            ("canary_scan_trace", "canary_scan", "not_found"),
            ("canary_scan_error_path", "canary_scan", "not_found"),
            ("canary_scan_artifact", "canary_scan", "not_found"),
            ("workflow_history_scan", "canary_scan", "not_found"),
            ("error_path_leak_detected", "fault_detection", "detected"),
            ("guard_bypass_detected", "fault_detection", "detected"),
        ),
        config_file="connection-policy.txt",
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
        required_checks=(
            ("admit_internal_upstream", "denial", "admitted"),
            ("deny_external_upstream", "denial", "external_judge_upstream_external"),
            ("deny_unknown_upstream", "denial", "external_judge_upstream_unknown"),
            ("deny_external_fallback", "denial", "external_judge_fallback_denied"),
            ("deny_unenumerated_fallbacks", "denial", "external_judge_fallback_denied"),
            ("deny_request_without_admission", "denial", "external_judge_admission_missing"),
            ("deny_weaker_project_setting", "denial", "external_judge_upstream_external"),
        ),
        config_file="cases.json",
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
        required_checks=(
            ("allow_standard_with_full_approval", "denial", "allowed"),
            ("deny_zero_egress_even_with_approval", "denial", "external_provider_profile_blocked"),
            ("deny_air_gapped_training", "denial", "external_provider_profile_blocked"),
            ("deny_standard_without_approval", "denial", "external_provider_not_approved"),
            (
                "deny_inference_approval_for_training",
                "denial",
                "external_provider_purpose_not_approved",
            ),
        ),
        config_file="cases.json",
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
    # FTF-H027-P4b: whether the declared private boundary routed this deployment's real
    # outbound calls. Never runnable inside the report itself: its reason says whether
    # SOVRA_PRIVATE_BOUNDARY was set where the report was built, so an unenforced
    # deployment is visibly `not_run` (verdict `not_qualified`), never qualified. The
    # identity provider is listed as its own surface, apart from dataset sources.
    "private_boundary_enforced": ProbeSpec(
        "FTF-H027-P4",
        "process",
        ("ipv4", "ipv6"),
        (
            "source",
            "preview",
            "data",
            "training",
            "judge",
            "registry",
            "history",
            # FTF-H027-P3c-1a: the browser origins the API admits (ingress, checked at start).
            "browser",
            "telemetry",
            "identity",
            "gateway",
            "secrets",
            "review",
        ),
        ("packages/security/privacy_boundary.py",),
        False,
        "private boundary not enforced: SOVRA_PRIVATE_BOUNDARY is unset",
        required_checks=_boundary_required_checks(),
        config_file=BOUNDARY_MANIFEST_RAW,
        collectible=True,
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
    "Evidence body digests are self-digests written by the probe run, not signatures: they "
    "detect partial or accidental edits, not a forger with write access to the evidence "
    "directory.",
)
IMAGE_DEFINITION = (
    "sha256 over the runner image name (GitHub ImageOS/ImageVersion, or the local platform), "
    "the Python version, the interpreter binary's sha256 and uv.lock's sha256; it is not a "
    "container image digest"
)


@dataclass(frozen=True)
class QualificationTarget:
    commit: str
    image_name: str
    image_digest: str

    def __post_init__(self) -> None:
        if type(self.commit) is not str or re.fullmatch(r"[0-9a-f]{40}", self.commit) is None:
            raise InvalidEvidenceError("target commit must be a 40-character git sha")
        if (
            type(self.image_name) is not str
            or not 0 < len(self.image_name) <= 200
            or (self.image_name != self.image_name.strip())
        ):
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


# FTF-H027-P3c-2: a deployed image has no git metadata, so it records its own commit when it
# is built (infra/internal/factory/Dockerfile writes this file from a build argument). It is a
# build-time claim that CI checks against the checkout, not a signature: whoever builds an
# image vouches for the value. Exactly 40 lowercase hex characters, nothing else.
BUILD_COMMIT_FILE = "BUILD_COMMIT"
_COMMIT_ID = re.compile(r"[0-9a-f]{40}")


class BuildCommitRecordError(ZeroEgressReportError):
    code = "zero_egress_build_commit_invalid"


def _recorded_commit(root: Path) -> str | None:
    """The image's build commit record, None when there is none. A record that is empty,
    malformed or the all-zero placeholder is a refusal: no evidence is written on a guess."""
    path = root / BUILD_COMMIT_FILE
    if not path.exists():
        return None
    try:
        text = path.read_bytes().decode("ascii")
    except (OSError, UnicodeDecodeError) as exc:
        raise BuildCommitRecordError("the build commit record cannot be read") from exc
    if _COMMIT_ID.fullmatch(text) is None or set(text) == {"0"}:
        raise BuildCommitRecordError("the build commit record is not a commit id")
    return text


def _git_head(root: Path) -> str:
    """The checked-out commit: the tree the probes actually imported. With git metadata, git
    decides and a build record that disagrees with it is a refusal (a stale record never
    overrides a checkout), and git metadata that cannot name a commit is a refusal too; with
    none at all, the image's own build record."""
    recorded = _recorded_commit(root)
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        # The record stands in for git only where there is no git metadata at all (an image).
        # A checkout whose git cannot name its commit (a corrupt or unborn repository, a
        # refused directory) is a refusal: its record is never used unchecked.
        if recorded is not None and not (root / ".git").exists():
            return recorded
        raise ZeroEgressReportError("cannot read the git commit being qualified") from exc
    if recorded not in (None, out[:40]):
        raise BuildCommitRecordError("the build commit record disagrees with the checkout")
    return out[:40]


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
    if type(value) is not str or not value or value.isspace() or len(value) > limit:
        raise InvalidEvidenceError(f"{what} must be a non-empty string of at most {limit} chars")
    return value


def _validate_check(check: object) -> dict[str, Any]:
    if not isinstance(check, Mapping):
        raise InvalidEvidenceError("every check must be a mapping")
    out: dict[str, Any] = {
        "check_id": _text(check.get("check_id"), "check_id", 120),
        "observed": _text(check.get("observed"), "observed", 120),
    }
    if out["observed"] == "not_run":
        out["reason"] = _text(check.get("reason"), "a not_run check's reason")
    elif check.get("reason") is not None:
        out["reason"] = _text(check.get("reason"), "reason")
    if check.get("ref") is not None:
        out["ref"] = _text(check.get("ref"), "ref", 200)
    for key in ("kind", "expected"):
        if check.get(key) is not None:
            out[key] = _text(check.get(key), key, 120)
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
    """Write one probe's evidence. `checks` carry check_id, observed, ref (the raw file the
    observation is in; every check that ran needs one) and, for not_run, a reason; kind and
    expected are copied from the probe's pinned `required_checks`. `raw_files` are the real
    bytes the probe observed or scanned; each is stored under ``raw/<probe_id>/`` and
    referenced by path and sha256. `config_digest` must be the sha256 of the probe's
    `config_file` raw file."""
    spec = PROBES.get(probe_id)
    if spec is None or not (spec.runnable or spec.collectible):
        raise InvalidEvidenceError(f"{probe_id!r} is not a runnable probe")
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
    pinned = {cid: (kind, expected) for cid, kind, expected in spec.required_checks}
    validated = [_validate_check(c) for c in checks]
    if sorted(c["check_id"] for c in validated) != sorted(pinned):
        raise InvalidEvidenceError("checks must be exactly the probe's required checks")
    for check in validated:
        check["kind"], check["expected"] = pinned[check["check_id"]]
        if "ref" in check:
            check["ref"] = f"raw/{probe_id}/{check['ref']}"
            if check["ref"] not in ref_paths:
                raise InvalidEvidenceError("ref must name one of this probe's raw files")
        elif check["observed"] != "not_run":
            raise InvalidEvidenceError("every check that ran must reference its raw evidence")
    config = raw_files.get(spec.config_file)
    if config is None or hashlib.sha256(config).hexdigest() != config_digest:
        raise InvalidEvidenceError("config_digest must be the sha256 of the config raw file")
    target = current_target(root)
    body = {
        "schema": EVIDENCE_SCHEMA,
        "evidence_id": str(uuid.uuid4()),
        "probe_id": probe_id,
        "source_task": spec.source_task,
        "commit": target.commit,
        "image": {"name": target.image_name, "digest": target.image_digest},
        "policy_digest": policy_digest(probe_id, root),
        "config_digest": hashlib.sha256(config).hexdigest(),
        "subject": {str(k): str(v)[:200] for k, v in (subject or {}).items()},
        "checks": validated,
        "raw_refs": raw_refs,
    }
    body["body_sha256"] = hashlib.sha256(_canonical(body)).hexdigest()
    path = out_dir / f"{probe_id}.evidence.json"
    path.write_bytes(json.dumps(body, indent=2, sort_keys=True).encode() + b"\n")
    return path


def _resolve(evidence_dir: Path, rel: object) -> Path | None:
    if type(rel) is not str:
        return None
    path = (evidence_dir / rel).resolve()
    if evidence_dir.resolve() not in path.parents or not path.is_file():
        return None
    return path


def _check_status(check: Mapping[str, Any], ok_refs: set[str], kind: str, expected: str) -> str:
    """Status of one check against its PINNED kind and expected value (the file's own
    `expected` is never consulted)."""
    if check.get("kind") != kind:
        return "failed"
    if check["observed"] == "not_run":
        return "not_run"
    if check.get("ref") not in ok_refs:
        return "unverified"
    if kind.startswith(ROUTED_KIND + ":"):
        return "passed" if routed_observation_passes(check["observed"]) else "failed"
    return "passed" if check["observed"] == expected else "failed"


def _load_probe(
    path: Path, evidence_dir: Path, target: QualificationTarget, root: Path
) -> tuple[str | None, dict[str, Any]]:
    """(probe_id or None, probe entry). Never raises for bad evidence: it is reported."""
    entry: dict[str, Any] = {"evidence_file": path.relative_to(evidence_dir).as_posix()}
    try:
        body = json.loads(path.read_bytes())
        if (
            not isinstance(body, dict)
            or str(body.get("schema")).encode() != EVIDENCE_SCHEMA.encode()
        ):
            raise ValueError("not a probe evidence file")
        claimed = body.pop("body_sha256", None)
        if type(claimed) is not str or hashlib.sha256(_canonical(body)).hexdigest() != claimed:
            # FTF-H027-P3c-2: with no usable probe_id the file's own name says whose evidence it
            # is (as for a corrupt file below), so it is that probe's, unreadable -- never
            # dropped in favour of a not_run reason.
            named = path.name.removesuffix(".evidence.json")
            claimed_id = body.get("probe_id")
            if not isinstance(claimed_id, str):
                claimed_id = named if named in PROBES else None
            return claimed_id, {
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
        # A corrupt <probe_id>.evidence.json is that probe's evidence, unreadable -- never
        # reported as if the probe had simply not been run.
        named = path.name.removesuffix(".evidence.json")
        return named if named in PROBES else None, {
            **entry,
            "status": "unreadable",
            "reasons": [f"unreadable: {exc}"[:300]],
        }

    reasons: list[str] = []
    ok_refs: set[str] = set()
    if not refs:
        reasons.append("no raw evidence referenced")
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
    if spec is None or not (spec.runnable or spec.collectible):
        return probe_id, {**entry, "status": "unexpected", "reasons": ["not a runnable probe"]}
    # FTF-H027-P3c-2: evidence from another boundary is a failed probe, never a passed one.
    unbound = _boundary_binding_reasons(body.get("subject")) if spec.collectible else []
    if spec.policy_modules and pol != policy_digest(probe_id, root):
        reasons.append("evidence policy digest differs from the current policy modules")
    config = (
        _resolve(evidence_dir, f"raw/{probe_id}/{spec.config_file}")
        if f"raw/{probe_id}/{spec.config_file}" in ok_refs
        else None
    )
    if config is None or _sha256_file(config) != body.get("config_digest"):
        reasons.append("config digest does not match the tested configuration file")
    by_id: dict[str, dict[str, Any]] = {}
    for check in checks:
        if check["check_id"] in by_id:
            return probe_id, {**entry, "status": "unreadable", "reasons": ["duplicate check id"]}
        by_id[check["check_id"]] = check
    extra = sorted(set(by_id) - {cid for cid, _, _ in spec.required_checks})
    statuses = []
    out_checks = []
    for cid, kind, expected in spec.required_checks:
        found = by_id.get(cid)
        if found is None:
            check = {"check_id": cid, "kind": kind, "expected": expected, "status": "missing"}
        else:
            check = found
            check["status"] = _check_status(check, ok_refs, kind, expected)
        statuses.append(check["status"])
        out_checks.append(check)
    entry["checks"] = out_checks
    if reasons:
        status = "stale"
    elif unbound:
        status = "failed"
        reasons += unbound
    elif extra:
        status = "unexpected"
        reasons.append(f"checks not in the probe's required set: {', '.join(extra)}"[:300])
    elif "failed" in statuses:
        status = "failed"
    elif "not_run" in statuses or "unverified" in statuses or "missing" in statuses:
        status = "incomplete"
    else:
        status = "passed"
    reasons += [
        f"{c['check_id']}: {c['status']}" + (f" ({c['reason']})" if "reason" in c else "")
        for c in out_checks
        if c["status"] != "passed"
    ]
    return probe_id, {**entry, "status": status, "reasons": reasons}


def _probes_for_this_build() -> dict[str, ProbeSpec]:
    """`PROBES`, with the private-boundary probe's not-run reason set for where the
    report is being built: unset, the deployment did not enforce the boundary at all;
    set, the boundary routed the calls but this report has no per-deployment
    routed-against-refused evidence for it yet (FTF-H027-P3). Both stay `not_run`."""
    probes = dict(PROBES)
    if "SOVRA_PRIVATE_BOUNDARY" in os.environ:
        probes["private_boundary_enforced"] = dataclasses.replace(
            PROBES["private_boundary_enforced"],
            not_run_reason=(
                "private boundary configured (SOVRA_PRIVATE_BOUNDARY set); per-deployment "
                "routed-against-refused evidence is FTF-H027-P3 work and is not collected here"
            ),
        )
    return probes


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
        if probe_id in PROBES and (PROBES[probe_id].runnable or PROBES[probe_id].collectible):
            found.setdefault(probe_id, []).append(entry)
        else:
            unexpected.append({"probe_id": probe_id, **entry})

    probes: list[dict[str, Any]] = []
    for probe_id, spec in _probes_for_this_build().items():
        base = {
            "probe_id": probe_id,
            "source_task": spec.source_task,
            "scope": spec.scope,
            "ip_families": list(spec.ip_families),
            "surfaces": list(spec.surfaces),
        }
        entries = found.get(probe_id, [])
        if not spec.runnable and not entries:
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
            "image": {
                "name": target.image_name,
                "digest": target.image_digest,
                "definition": IMAGE_DEFINITION,
            },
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
        for check_id, _pinned_expected, fn in cases:
            observed = _code(fn, ok)
            checks.append({"check_id": check_id, "observed": observed, "ref": "calls.jsonl"})
            log.append({"check_id": check_id, "observed": observed})
        raw = b"\n".join(_canonical(line) for line in log) + b"\n"
        cases_json = _canonical([list(c) for c in PROBES[probe_id].required_checks])
        paths.append(
            write_probe_evidence(
                out_dir,
                probe_id,
                checks,
                {"calls.jsonl": raw, "cases.json": cases_json},
                hashlib.sha256(cases_json).hexdigest(),
                root=root,
            )
        )
    return paths
