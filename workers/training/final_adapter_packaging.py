"""Final adapter packaging, the package itself (FTF-0715-P1; FINE_TUNING_FACTORY_RELEASE_1.md
Sections 13-17, 68, 77; AF-09, AF-18).

`build_adapter_package` turns one finished training publication (`<job>/publication.json`, written
by the Axolotl supervisor) into the adapter package: the actual files a served adapter needs and
one manifest that binds them to the base, tokenizer, chat template, license and the publication.
It builds and validates only. It writes nothing, stores nothing and registers nothing: storing the
package in private object storage and registering the candidate model version is FTF-0715-P2, and
`training-job run` calling it is FTF-0715-P3. Training having completed authorizes no promotion
(Law 13): nothing here approves anything for serving.

What it reads is only what the publication's checkpoint hash manifest (FTF-0713-P1) vouches for,
re-hashed now:

1. the publication is this training config's and its manifest is present, whole, unedited and the
   publication's own, lists only train and validation data (Law 12) and records the artifact as
   adapter-only (`checkpoint_manifest.published_artifact`);
2. the directory offered is the published artifact, `<job>/output`, never a checkpoint or any
   other directory, and holds no symbolic link;
3. its files are, name for name, size for size and sha256 for sha256, the ones published;
4. the five packaged files are among them: the adapter (`adapter_config.json`,
   `adapter_model.safetensors`), the tokenizer the run saved (`tokenizer.json`,
   `tokenizer_config.json`) and its chat template (`chat_template.jinja`). Nothing else in the
   output is packaged (the trainer's log, its README and the base's `config.json` stay behind; so
   does every full-resume state file, which lives only in checkpoints);
5. the base is resolved: a canonical artifact id, a pinned revision (FTF-0301's rule), a sha256
   weights digest, the tokenizer at that same revision, an accepted license's id, and the base
   directory manifest the publication recorded (`base_manifest_sha256`);
6. the chat template packaged is the base's verified one (its sha256 is the base's
   `chat_template_sha256`).

The base facts are typed inputs in this slice (`BaseRefs`); FTF-0715-P3 persists them at prepare
time and binds them by hash into what the publication vouches for.

The manifest (`ftf.adapter_package.v1`) records the files, the base references, the tokenizer
revision, the chat template digest, the license id inherited from the base artifact, the
publication (generation, sha256, checkpoint manifest sha256), `full_resume_eligible: false`
(`adapter_only`), and `weights_digest`: the FTF-0304 local-manifest digest of the packaged files,
computed exactly as `app.artifacts.local_artifact_resolver` computes it, so a copy of the package
materialised under an approved root verifies under the existing serving check unchanged. Its own
canonical sha256 is `manifest_sha256`.

Every refusal is a typed `PackagingError` (`code`, `reason`); the negative clause ("absent files
or unresolved base revision prevent artifact-validation completion") is `artifact_file_missing`
and `base_unresolved`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from app.artifacts.artifact_schema import WEIGHTS_DIGEST_PATTERN_SOURCE, is_pinned_revision
from workers.training.adapters.axolotl_adapter.checkpoint_manifest import (
    ManifestError,
    manifest_sha256,
    published_artifact,
)
from workers.training.adapters.axolotl_adapter.supervisor import _has_symbolic_link, _publish

__all__ = [
    "ADAPTER_FILES",
    "CHAT_TEMPLATE_FILE",
    "PACKAGED_FILES",
    "PACKAGE_SCHEMA",
    "PACKAGING_ERROR_CODES",
    "TOKENIZER_FILES",
    "AdapterPackage",
    "BaseRefs",
    "PackagedFile",
    "PackagingError",
    "build_adapter_package",
    "local_manifest_sha256",
]

PACKAGE_SCHEMA: Final = "ftf.adapter_package.v1"
ADAPTER_FILES: Final = ("adapter_config.json", "adapter_model.safetensors")
TOKENIZER_FILES: Final = ("tokenizer.json", "tokenizer_config.json")
CHAT_TEMPLATE_FILE: Final = "chat_template.jinja"
PACKAGED_FILES: Final = tuple(sorted((*ADAPTER_FILES, *TOKENIZER_FILES, CHAT_TEMPLATE_FILE)))
PACKAGING_ERROR_CODES: Final = (
    "artifact_changed_since_publication",
    "artifact_file_missing",
    "base_differs_from_publication",
    "base_unresolved",
    "chat_template_differs_from_base",
    "held_out_data_refused",
    "manifest_refused",
    "not_the_published_artifact",
    "publication_unreadable",
)
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_WEIGHTS_DIGEST: Final = re.compile(WEIGHTS_DIGEST_PATTERN_SOURCE)
_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_REVISION: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
_LICENSE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,99}")


class PackagingError(Exception):
    """The package cannot be built (the text is the stable code and reason only)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class BaseRefs:
    """What the prepared job verified about the base (FTF-0706 / FTF-0707), by reference."""

    trainable_artifact_id: str
    base_model_revision: str
    weights_digest: str
    base_manifest_sha256: str
    tokenizer_revision: str
    chat_template_sha256: str
    license_id: str


@dataclass(frozen=True)
class PackagedFile:
    name: str
    size: int
    sha256: str
    path: Path


@dataclass(frozen=True)
class AdapterPackage:
    files: tuple[PackagedFile, ...]
    document: Mapping[str, Any]
    manifest_bytes: bytes
    manifest_sha256: str
    weights_digest: str


def local_manifest_sha256(files: tuple[tuple[str, int, str], ...]) -> str:
    """The FTF-0304 local-manifest digest of (relative path, size, sha256) entries, as
    `app.artifacts.local_artifact_resolver` computes it for a directory holding exactly them."""
    digest = hashlib.sha256()
    for name, size, sha in sorted(files):
        digest.update(f"{name}\0{sha}\0{size}\n".encode())
    return digest.hexdigest()


def _unresolved(reason: str) -> PackagingError:
    return PackagingError("base_unresolved", reason)


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _check_base(base: BaseRefs) -> None:
    if not _matches(_UUID, base.trainable_artifact_id):
        raise _unresolved("base_artifact_id_invalid")
    if not _matches(_REVISION, base.base_model_revision):
        raise _unresolved("base_revision_missing")
    if not is_pinned_revision(base.base_model_revision):
        raise _unresolved("base_revision_not_pinned")
    if not _matches(_WEIGHTS_DIGEST, base.weights_digest):
        raise _unresolved("base_weights_digest_invalid")
    if not _matches(_SHA256, base.base_manifest_sha256):
        raise _unresolved("base_manifest_digest_invalid")
    if type(base.tokenizer_revision) is not str or base.tokenizer_revision != (
        base.base_model_revision
    ):
        raise _unresolved("tokenizer_revision_differs_from_base")
    if not _matches(_SHA256, base.chat_template_sha256):
        raise _unresolved("chat_template_digest_invalid")
    if not _matches(_LICENSE, base.license_id):
        raise _unresolved("license_id_missing")


def _read_publication(job_directory: Path, training_config_sha256: str) -> tuple[Any, bytes]:
    path = job_directory / "publication.json"
    try:
        if path.is_symlink() or not path.is_file():
            raise OSError
        body = path.read_bytes()
        document = json.loads(body.decode("ascii"))
    except (OSError, ValueError):
        raise PackagingError("publication_unreadable", "no_readable_publication") from None
    recorded = document.get("training_config_sha256") if type(document) is dict else None
    if type(recorded) is not str or not hmac.compare_digest(recorded, training_config_sha256):
        raise PackagingError("publication_unreadable", "publication_of_another_training_config")
    if type(document.get("generation")) is not int:
        raise PackagingError("publication_unreadable", "publication_has_no_generation")
    return document, body


def build_adapter_package(
    job_directory: Path,
    artifact_directory: Path,
    base: BaseRefs,
    *,
    training_config_sha256: str,
) -> AdapterPackage:
    """See the module docstring. `artifact_directory` is the directory offered as the artifact; it
    must be the job's published one."""
    _check_base(base)
    publication, body = _read_publication(job_directory, training_config_sha256)
    try:
        vouched = published_artifact(publication)
    except ManifestError as exc:
        if exc.reason == "held_out_data_refused":
            raise PackagingError(
                "held_out_data_refused", "manifest_lists_a_held_out_role"
            ) from None
        raise PackagingError("manifest_refused", exc.reason) from None
    if not hmac.compare_digest(
        str(publication.get("base_manifest_sha256")), base.base_manifest_sha256
    ):
        raise PackagingError(
            "base_differs_from_publication", "base_manifest_is_not_the_published_one"
        )
    if artifact_directory != job_directory / "output":
        raise PackagingError("not_the_published_artifact", "directory_is_not_the_job_output")
    try:
        if not artifact_directory.is_dir() or _has_symbolic_link(artifact_directory):
            raise PackagingError("artifact_changed_since_publication", "output_missing_or_linked")
        current = _publish(artifact_directory, None).files
    except OSError:
        raise PackagingError("artifact_changed_since_publication", "output_unreadable") from None
    by_name = {name: (name, size, sha) for name, size, sha in vouched}
    missing = [name for name in PACKAGED_FILES if name not in by_name]
    if missing or any(not (artifact_directory / name).is_file() for name in PACKAGED_FILES):
        raise PackagingError("artifact_file_missing", "required_file_absent")
    if sorted(current) != sorted(vouched):
        raise PackagingError("artifact_changed_since_publication", "files_differ_from_published")
    packaged = tuple(by_name[name] for name in PACKAGED_FILES)
    if not hmac.compare_digest(by_name[CHAT_TEMPLATE_FILE][2], base.chat_template_sha256):
        raise PackagingError("chat_template_differs_from_base", "template_is_not_the_verified_one")
    weights_digest = f"sha256:{local_manifest_sha256(packaged)}"
    document: dict[str, Any] = {
        "schema": PACKAGE_SCHEMA,
        "training_config_sha256": training_config_sha256,
        "publication": {
            "generation": publication["generation"],
            "sha256": hashlib.sha256(body).hexdigest(),
            "checkpoint_manifest_sha256": publication["manifest"]["manifest_sha256"],
        },
        "files": [list(row) for row in packaged],
        "weights_digest": weights_digest,
        "base": {
            "trainable_artifact_id": base.trainable_artifact_id,
            "base_model_revision": base.base_model_revision,
            "weights_digest": base.weights_digest,
            "base_manifest_sha256": base.base_manifest_sha256,
        },
        "tokenizer": {"revision": base.tokenizer_revision, "files": list(TOKENIZER_FILES)},
        "chat_template": {"file": CHAT_TEMPLATE_FILE, "sha256": base.chat_template_sha256},
        "license": {
            "license_id": base.license_id,
            "inherited_from_trainable_artifact_id": base.trainable_artifact_id,
        },
        "full_resume_eligible": False,
        "not_eligible_reasons": ["adapter_only"],
    }
    digest = manifest_sha256(document)
    document["manifest_sha256"] = digest
    return AdapterPackage(
        files=tuple(
            PackagedFile(name=name, size=size, sha256=sha, path=artifact_directory / name)
            for name, size, sha in packaged
        ),
        document=MappingProxyType(document),
        manifest_bytes=json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii"),
        manifest_sha256=digest,
        weights_digest=weights_digest,
    )
