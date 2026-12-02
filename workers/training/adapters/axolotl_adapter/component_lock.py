"""FTF-R003-P2 -- the axolotl ComponentVersionLock entry, checked at every Axolotl run start.

Sections 77.5 / 84.7 and the frozen FTF-R001 contract `spec/component-lock.schema.json`
(`$defs/componentVersionLock`), built the way FTF-R004-P6 built the inspect_ai entry
(`workers/evaluation/adapters/inspect_adapter/component_lock.py`). `verify_installed_axolotl_lock`
reads the repository `uv.lock` and the installed `axolotl` distribution and either returns the
verified facts or raises `ComponentLockError` (code `component_lock_mismatch`).

What is compared (the installed wheel's own sha256 is not recoverable from site-packages):

1. `uv.lock` holds exactly one `axolotl` package whose one wheel's sha256 is a wheel qualified here
   (`QUALIFIED_AXOLOTL_WHEELS`: locked wheel sha256 -> version and installed-content digest). The
   mapping was recorded by downloading `axolotl-0.21.1-py3-none-any.whl` from PyPI, checking its
   sha256 against `uv.lock`, and hashing the sorted `axolotl/` rows of the wheel's own RECORD. Any
   other locked wheel (a `uv.lock` bump) is refused until it is requalified here (Law 15).
2. The installed distribution's version equals the qualified version.
3. Every installed `axolotl/` file listed in RECORD hashes to its RECORD value, no unrecorded file
   sits in the package (`__pycache__` aside; files the locked `axolotl-contribs-lgpl` /
   `axolotl-contribs-mit` distributions install into the namespace are checked against their own
   RECORD), and the digest of the sorted `path,hash` RECORD rows
   equals the qualified installed-content digest.

A missing or unparseable `uv.lock`, a missing entry, or unreadable metadata or RECORD is a refusal,
never a pass (Law 17).

Entry fields: `image_digest` is the locked wheel's sha256 (Axolotl runs as a pinned worker package,
not an image); `configuration_digest` is the sha256 of the canonical JSON of
`AXOLOTL_RUN_CONFIGURATION` (the launch form the supervisor uses: module, isolated interpreter,
offline/telemetry environment); `supported_api_versions` names the Axolotl config schema the
compiler targets; `qualification_status` is `pending` (qualifying the lock is FTF-R008).

DEFERRED (disclosed): the persistent ComponentVersionLock entity and the seven-entry lock set are
FTF-R008/FTF-R009; this module builds and checks only the axolotl entry.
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

from workers.training.adapters.axolotl_adapter.config_compiler import OFFLINE_ENVIRONMENT

__all__ = [
    "AXOLOTL_RUN_CONFIGURATION",
    "CODE_COMPONENT_LOCK_MISMATCH",
    "QUALIFIED_AXOLOTL_WHEELS",
    "UV_LOCK_PATH",
    "ComponentLockError",
    "VerifiedAxolotlLock",
    "build_axolotl_lock_entry",
    "lock_entry_sha256",
    "verify_installed_axolotl_lock",
]

CODE_COMPONENT_LOCK_MISMATCH = "component_lock_mismatch"
COMPONENT_KEY = "axolotl"
DISTRIBUTION_NAME = "axolotl"
PACKAGE_PREFIX = "axolotl/"
# Locked axolotl dependencies that install modules into the `axolotl/` namespace
# (`axolotl/contribs/lgpl`, `axolotl/contribs/mit`).
NAMESPACE_CONTRIBUTORS = ("axolotl-contribs-lgpl", "axolotl-contribs-mit")
UV_LOCK_PATH = Path(__file__).resolve().parents[4] / "uv.lock"

# locked wheel sha256 -> (version, sha256 of the wheel RECORD's sorted `axolotl/` rows)
QUALIFIED_AXOLOTL_WHEELS: dict[str, tuple[str, str]] = {
    "3c0af0b1e381617c0df7c97a456ebccb4f1746116e5419c6601d9d15507c10d2": (
        "0.21.1",
        "510130bb357eb3b3514386231c0ec1d9b22efab457f909e14aa2abe6afc7134b",
    ),
}

# How the supervisor launches the pinned release (FTF-R003-P2 supervisor.py).
AXOLOTL_RUN_CONFIGURATION: Mapping[str, Any] = MappingProxyType(
    {
        "entry_module": "axolotl.cli.train",
        "interpreter_flags": ["-I"],
        "environment": dict(OFFLINE_ENVIRONMENT),
        "launcher": "none",
    }
)
CONFIG_SCHEMA_VERSION = "axolotl-config/0.21"
# The license text's opening words, whitespace-normalized.
_APACHE_2_TITLE = "Apache License Version 2.0"
# exact name membership: a near-miss name is a different package
_LOCKED_NAMES = frozenset({DISTRIBUTION_NAME})


class ComponentLockError(Exception):
    """The installed axolotl does not match its lock, or the lock cannot be read."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"{CODE_COMPONENT_LOCK_MISMATCH}: {detail}")
        self.code = CODE_COMPONENT_LOCK_MISMATCH
        self.detail = detail


@dataclass(frozen=True)
class VerifiedAxolotlLock:
    package_version: str
    wheel_sha256: str
    dependencies: tuple[str, ...]
    license_evidence: str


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
    matches = [p for p in packages if type(p) is dict and p.get("name") in _LOCKED_NAMES]
    if len(matches) != 1:
        raise ComponentLockError("uv.lock axolotl entry count")
    return matches[0]


def _locked_wheel_sha256(package: dict[str, Any]) -> str:
    wheels = package.get("wheels")
    if type(wheels) is not list or len(wheels) != 1 or type(wheels[0]) is not dict:
        raise ComponentLockError("uv.lock axolotl wheel count")
    digest = wheels[0].get("hash")
    if type(digest) is not str or not digest.startswith("sha256:"):
        raise ComponentLockError("uv.lock axolotl wheel hash")
    return digest.removeprefix("sha256:")


def _installed_distribution(name: str = DISTRIBUTION_NAME) -> metadata.Distribution:
    return metadata.distribution(name)


def _verified_rows(dist: metadata.Distribution) -> list[tuple[str, str]]:
    """The distribution's RECORD rows under `axolotl/`, each file checked against its hash."""
    text = dist.read_text("RECORD")
    if not text:
        raise ComponentLockError("installed RECORD unreadable")
    rows = sorted(
        (row[0], row[1])
        for row in csv.reader(text.splitlines())
        if row and row[0].startswith(PACKAGE_PREFIX)
    )
    site = Path(str(dist.locate_file("")))
    for path, recorded in rows:
        try:
            data = (site / path).read_bytes()
        except OSError as exc:
            raise ComponentLockError("installed file missing") from exc
        algorithm, _, expected = recorded.partition("=")
        # RECORD stores the urlsafe base64 sha256 without its one `=` of padding
        actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()
        if algorithm != "sha256" or actual != expected + "=":
            raise ComponentLockError("installed file differs from RECORD")
    return rows


def _installed_content_sha256(dist: metadata.Distribution) -> str:
    """Digest of axolotl's own verified `axolotl/` rows. Files the locked namespace contributors
    install into `axolotl/` are verified against their own RECORD; any other file is refused."""
    package_rows = _verified_rows(dist)
    if not package_rows:
        raise ComponentLockError("installed RECORD lists no package file")
    recorded_paths = {path for path, _ in package_rows}
    for name in NAMESPACE_CONTRIBUTORS:
        try:
            contributor = _installed_distribution(name)
        except metadata.PackageNotFoundError as exc:
            raise ComponentLockError("namespace contributor missing") from exc
        recorded_paths |= {path for path, _ in _verified_rows(contributor)}
    site = Path(str(dist.locate_file("")))
    for file in (site / PACKAGE_PREFIX).rglob("*"):
        if file.is_file() and "__pycache__" not in file.parts:
            if file.relative_to(site).as_posix() not in recorded_paths:
                raise ComponentLockError("unrecorded file in the installed package")
    return _sha256("\n".join(f"{path},{recorded}" for path, recorded in package_rows).encode())


def verify_installed_axolotl_lock(lock_path: Path | None = None) -> VerifiedAxolotlLock:
    """Compares the installed axolotl with `uv.lock` or raises `ComponentLockError`."""
    package = _locked_package(UV_LOCK_PATH if lock_path is None else lock_path)
    wheel_sha256 = _locked_wheel_sha256(package)
    qualified = QUALIFIED_AXOLOTL_WHEELS.get(wheel_sha256)
    if qualified is None:
        raise ComponentLockError("locked wheel not qualified")
    qualified_version, qualified_content = qualified
    if package.get("version") != qualified_version:
        raise ComponentLockError("locked version")
    try:
        dist = _installed_distribution()
        installed_version = dist.version
        license_files = dist.metadata.get_all("License-File") or []
        license_text = dist.read_text(f"licenses/{license_files[0]}") if license_files else None
    except (metadata.PackageNotFoundError, OSError) as exc:
        raise ComponentLockError("installed metadata unreadable") from exc
    if installed_version != qualified_version:
        raise ComponentLockError("installed version")
    # The pinned release ships the Apache License 2.0 text (no License metadata field).
    if license_text is None or not " ".join(license_text.split()).startswith(_APACHE_2_TITLE):
        raise ComponentLockError("installed license metadata")
    if _installed_content_sha256(dist) != qualified_content:
        raise ComponentLockError("installed content")
    dependencies = package.get("dependencies")
    if type(dependencies) is not list or not all(
        type(dep) is dict and type(dep.get("name")) is str for dep in dependencies
    ):
        raise ComponentLockError("uv.lock axolotl dependencies")
    return VerifiedAxolotlLock(
        package_version=installed_version,
        wheel_sha256=wheel_sha256,
        dependencies=tuple(sorted({dep["name"] for dep in dependencies})),
        license_evidence=f"Apache-2.0 (dist-info licenses/{license_files[0]})",
    )


def build_axolotl_lock_entry(verified: VerifiedAxolotlLock) -> dict[str, Any]:
    """The axolotl `$defs/componentVersionLock` entry of `spec/component-lock.schema.json`."""
    configuration = dict(AXOLOTL_RUN_CONFIGURATION)
    configuration["environment"] = dict(configuration["environment"])
    return {
        "component_key": COMPONENT_KEY,
        "package_version": verified.package_version,
        "image_digest": f"sha256:{verified.wheel_sha256}",
        "dependencies": list(verified.dependencies),
        "configuration_digest": f"sha256:{_sha256(_canonical(configuration))}",
        "supported_api_versions": [CONFIG_SCHEMA_VERSION],
        "source_license_evidence": verified.license_evidence,
        "qualification_status": "pending",
    }


def lock_entry_sha256(entry: dict[str, Any]) -> str:
    return _sha256(_canonical(entry))
