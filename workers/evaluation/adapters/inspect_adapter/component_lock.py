"""FTF-R004-P6 -- the inspect_ai ComponentVersionLock entry, checked at every bridge run start.

Sections 77.5 / 84.7 and the frozen FTF-R001 contract `spec/component-lock.schema.json`
(`$defs/componentVersionLock`). `verify_installed_inspect_lock` reads the repository `uv.lock` and
the installed `inspect-ai` distribution and either returns the verified facts or raises
`ComponentLockError` (stable `code`). `build_inspect_lock_entry` turns the verified facts into the
schema's lock entry; `lock_entry_sha256` is the sha256 of its canonical JSON (sorted keys, no
whitespace), which the bridge returns and the EvaluationRun compatibility tuple records.

What is compared, exactly (the installed wheel's own sha256 is not recoverable from
site-packages -- an installer keeps the unpacked files and their RECORD, not the archive):

1. `uv.lock` holds exactly one `inspect-ai` package whose version equals the installed
   distribution's version, and exactly one wheel whose sha256 is a wheel this module qualified
   (`QUALIFIED_INSPECT_WHEELS`: locked wheel sha256 -> version and installed-content digest).
   The mapping was recorded by downloading the locked wheel, checking its sha256 against
   `uv.lock`, and hashing the `inspect_ai/` rows of the wheel's own RECORD. Any other locked
   wheel (a `uv.lock` bump) is refused until it is requalified here (Law 15).
2. The installed distribution's version equals the qualified version.
3. Every installed `inspect_ai/` file listed in RECORD hashes to its RECORD value, no
   unrecorded file sits in the package (`__pycache__` byte-code aside: it is written at import
   time and is not part of the wheel), and the sha256 of the sorted `path,hash` RECORD rows of
   `inspect_ai/` equals the qualified installed-content digest -- so the installed package files
   are the locked wheel's files.

Installer-written files (`INSTALLER`, `REQUESTED`, the console script) and the dist-info
metadata files are outside the package-content digest; the version comes from METADATA.
A missing or unparseable `uv.lock`, a missing `inspect-ai` entry, or unreadable metadata or
RECORD is a refusal, never a pass (Law 17).

Entry fields: `image_digest` is the locked wheel's sha256 -- the schema requires a
`sha256:<hex>` string and inspect_ai runs in-process from that wheel (no container image), so the
wheel is the only content-addressed artifact there is; `configuration_digest` is the sha256 of
the canonical JSON of `INSPECT_EVAL_CONFIGURATION`, the exact keyword arguments the bridge passes
to `inspect_ai.eval`; `supported_api_versions` names the Inspect eval-log format version the
pinned release writes (`EvalLog.version`), which FTF-R004-P4 reads; `qualification_status` is
`pending`, because qualifying a lock entry is FTF-R008's ComponentVersionLock work.

DEFERRED (disclosed): the persistent ComponentVersionLock entity and the complete seven-entry
lock set (the FTF-R001 document) are FTF-R008/FTF-R009; this module builds and checks only the
inspect_ai entry, and stores nothing but its digest in the run's compatibility tuple.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from types import MappingProxyType
from typing import Any

__all__ = [
    "CODE_COMPONENT_LOCK_MISMATCH",
    "INSPECT_EVAL_CONFIGURATION",
    "QUALIFIED_INSPECT_WHEELS",
    "UV_LOCK_PATH",
    "ComponentLockError",
    "VerifiedInspectLock",
    "build_inspect_lock_entry",
    "lock_entry_sha256",
    "verify_installed_inspect_lock",
]

CODE_COMPONENT_LOCK_MISMATCH = "component_lock_mismatch"

COMPONENT_KEY = "inspect_ai"
DISTRIBUTION_NAME = "inspect-ai"
PACKAGE_PREFIX = "inspect_ai/"
UV_LOCK_PATH = Path(__file__).resolve().parents[4] / "uv.lock"

# locked wheel sha256 -> (version, sha256 of the wheel RECORD's sorted `inspect_ai/` rows)
QUALIFIED_INSPECT_WHEELS: dict[str, tuple[str, str]] = {
    "cdd8ec3210da3874d4b3a01f482d36b66398b1e9685cc4aa0722b37e607e1512": (
        "0.3.269",
        "ea81eec01c301813c6c8d71256e1e95bb3ffc19a3e43c69454039aa3c214427e",
    ),
}

# The exact keyword arguments the bridge passes to `inspect_ai.eval` (besides the task and its
# private log directory): model-less, local, one sample and task at a time.
INSPECT_EVAL_CONFIGURATION: Mapping[str, Any] = MappingProxyType(
    {
        "model": "none/none",
        "log_samples": True,
        "display": "none",
        "max_samples": 1,
        "max_tasks": 1,
        "fail_on_error": False,
        "score": True,
    }
)


class ComponentLockError(Exception):
    """The installed inspect_ai does not match its lock, or the lock cannot be read."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"{CODE_COMPONENT_LOCK_MISMATCH}: {detail}")
        self.code = CODE_COMPONENT_LOCK_MISMATCH
        self.detail = detail


@dataclass(frozen=True)
class VerifiedInspectLock:
    package_version: str
    wheel_sha256: str
    dependencies: tuple[str, ...]
    license_evidence: str
    eval_log_format: int


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _locked_package(lock_path: Path) -> dict[str, Any]:
    try:
        document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ComponentLockError("uv.lock unreadable") from exc
    packages = document.get("package")
    if type(packages) is not list:
        raise ComponentLockError("uv.lock has no package table")
    # the exact uv.lock (normalized) project name, compared as written
    matches = [p for p in packages if type(p) is dict and p.get("name") == "inspect-ai"]
    if len(matches) != 1:
        raise ComponentLockError("uv.lock inspect-ai entry count")
    return matches[0]


def _locked_wheel_sha256(package: dict[str, Any]) -> str:
    wheels = package.get("wheels")
    if type(wheels) is not list or len(wheels) != 1 or type(wheels[0]) is not dict:
        raise ComponentLockError("uv.lock inspect-ai wheel count")
    digest = wheels[0].get("hash")
    if type(digest) is not str or not digest.startswith("sha256:"):
        raise ComponentLockError("uv.lock inspect-ai wheel hash")
    return digest.removeprefix("sha256:")


def _installed_distribution() -> metadata.Distribution:
    return metadata.distribution(DISTRIBUTION_NAME)


def _record_rows(dist: metadata.Distribution) -> list[list[str]]:
    text = dist.read_text("RECORD")
    if not text:
        raise ComponentLockError("installed RECORD unreadable")
    return [row for row in csv.reader(text.splitlines()) if row]


def _installed_content_sha256(dist: metadata.Distribution) -> str:
    """Checks each installed `inspect_ai/` file against its RECORD hash and returns the digest
    of the sorted `path,hash` rows."""
    package_rows = sorted(
        (row[0], row[1]) for row in _record_rows(dist) if row[0].startswith(PACKAGE_PREFIX)
    )
    if not package_rows:
        raise ComponentLockError("installed RECORD lists no package file")
    site = Path(str(dist.locate_file("")))
    for path, recorded in package_rows:
        try:
            data = (site / path).read_bytes()
        except OSError as exc:
            raise ComponentLockError("installed file missing") from exc
        algorithm, _, expected = recorded.partition("=")
        # RECORD stores the urlsafe base64 sha256 without its one `=` of padding
        actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()
        if algorithm != "sha256" or actual != expected + "=":
            raise ComponentLockError("installed file differs from RECORD")
    recorded_paths = {path for path, _ in package_rows}
    for file in (site / PACKAGE_PREFIX).rglob("*"):
        if file.is_file() and "__pycache__" not in file.parts:
            if file.relative_to(site).as_posix() not in recorded_paths:
                raise ComponentLockError("unrecorded file in the installed package")
    return _sha256("\n".join(f"{path},{recorded}" for path, recorded in package_rows).encode())


def verify_installed_inspect_lock(lock_path: Path | None = None) -> VerifiedInspectLock:
    """Compares the installed inspect-ai with `uv.lock` (see the module docstring) or raises
    `ComponentLockError`."""
    package = _locked_package(UV_LOCK_PATH if lock_path is None else lock_path)
    wheel_sha256 = _locked_wheel_sha256(package)
    qualified = QUALIFIED_INSPECT_WHEELS.get(wheel_sha256)
    if qualified is None:
        raise ComponentLockError("locked wheel not qualified")
    qualified_version, qualified_content = qualified
    if package.get("version") != qualified_version:
        raise ComponentLockError("locked version")
    try:
        dist = _installed_distribution()
        installed_version = dist.version
        license_name = dist.metadata["License"]
        license_file = dist.metadata["License-File"]
    except (metadata.PackageNotFoundError, OSError, KeyError) as exc:
        raise ComponentLockError("installed metadata unreadable") from exc
    if installed_version != qualified_version:
        raise ComponentLockError("installed version")
    if not license_name or not license_file:
        raise ComponentLockError("installed license metadata")
    if _installed_content_sha256(dist) != qualified_content:
        raise ComponentLockError("installed content")
    dependencies = package.get("dependencies")
    if type(dependencies) is not list or not all(
        type(dep) is dict and type(dep.get("name")) is str for dep in dependencies
    ):
        raise ComponentLockError("uv.lock inspect-ai dependencies")
    from inspect_ai.log import EvalLog

    return VerifiedInspectLock(
        package_version=installed_version,
        wheel_sha256=wheel_sha256,
        dependencies=tuple(sorted({dep["name"] for dep in dependencies})),
        license_evidence=f"{license_name} ({license_file})",
        eval_log_format=EvalLog.model_fields["version"].default,
    )


def build_inspect_lock_entry(verified: VerifiedInspectLock) -> dict[str, Any]:
    """The inspect_ai `$defs/componentVersionLock` entry of `spec/component-lock.schema.json`."""
    return {
        "component_key": COMPONENT_KEY,
        "package_version": verified.package_version,
        "image_digest": f"sha256:{verified.wheel_sha256}",
        "dependencies": list(verified.dependencies),
        "configuration_digest": f"sha256:{_sha256(_canonical(dict(INSPECT_EVAL_CONFIGURATION)))}",
        "supported_api_versions": [f"inspect-eval-log/{verified.eval_log_format}"],
        "source_license_evidence": verified.license_evidence,
        "qualification_status": "pending",
    }


def lock_entry_sha256(entry: dict[str, Any]) -> str:
    return _sha256(_canonical(entry))
