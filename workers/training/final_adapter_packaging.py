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
4. from the output, three files are packaged: the adapter (`adapter_config.json`,
   `adapter_model.safetensors`) and the chat template the run saved (`chat_template.jinja`).
   Nothing else in the output is packaged (the trainer's log, its README, the base's
   `config.json`, the tokenizer the trainer saved; every full-resume state file lives only in
   checkpoints);
5. the base is resolved: a canonical artifact id, a pinned revision (FTF-0301's rule), a sha256
   weights digest, the tokenizer at that same revision with the sha256 of each of its files
   (FTF-0706), an accepted license's id, and the base directory manifest the publication
   recorded (`base_manifest_sha256`);
6. the chat template packaged is the base's verified one (its sha256 is the base's
   `chat_template_sha256`);
7. the TOKENIZER packaged is the base artifact's verified tokenizer, never the trainer's copy: the
   two files are read from the job's base directory (`<job>/base`), which must still hash to the
   manifest the publication recorded, and each must hash to its FTF-0706 digest. Only then is the
   base's tokenizer revision recorded. Training rows were rendered with that tokenizer
   (FTF-0707), so serving must load the same one;
8. the tokenizer the trainer saved is recorded by its own digests as an observation, and must
   assign every token the id the base assigns it and add no token id of its own; every token its
   `tokenizer_config.json` declares in `added_tokens_decoder` must be a base token with its base
   id, and every special token it names (`bos_token` ... `mask_token`,
   `additional_special_tokens`) must be a base token (`tokenizer_differs_from_base`): a token the
   trainer added means resized embeddings, which serving on the base tokenizer cannot represent.

The base facts (`BaseRefs`) are what `prepare` verified and recorded (FTF-0715-P3): `base_facts`
builds that record (`ftf.base_facts.v1`) and `base_refs_from_facts` reads it back. `prepare`
writes it into the compiled job's manifest, under the inputs digest `run` verifies, so packaging
never re-resolves the base; an absent or partial record is `base_unresolved`.

The manifest (`ftf.adapter_package.v1`) records the files, the base references, the tokenizer
revision, the chat template digest, the license id inherited from the base artifact, the
publication (generation, sha256, checkpoint manifest sha256), the trainer-saved tokenizer as an
observation (`trainer_saved_tokenizer`), `full_resume_eligible: false`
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
from workers.training.adapters.axolotl_adapter.supervisor import (
    AxolotlRunError,
    _has_symbolic_link,
    _publish,
    base_manifest_sha256,
)

__all__ = [
    "ADAPTER_FILES",
    "BASE_FACTS_SCHEMA",
    "CHAT_TEMPLATE_FILE",
    "PACKAGED_FILES",
    "PACKAGE_SCHEMA",
    "PACKAGING_ERROR_CODES",
    "TOKENIZER_FILES",
    "AdapterPackage",
    "BaseRefs",
    "PackagedFile",
    "PackagingError",
    "SPECIAL_TOKEN_FIELDS",
    "base_facts",
    "base_refs_from_facts",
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
    "tokenizer_differs_from_base",
)
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_WEIGHTS_DIGEST: Final = re.compile(WEIGHTS_DIGEST_PATTERN_SOURCE)
_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_REVISION: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
_LICENSE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,99}")
_DECIMAL: Final = re.compile(r"0|[1-9][0-9]{0,9}")
# The special tokens a Hugging Face `tokenizer_config.json` names by text (besides the list
# `additional_special_tokens`): a fast tokenizer adds any of them its vocabulary lacks on load.
SPECIAL_TOKEN_FIELDS: Final = (
    "bos_token",
    "eos_token",
    "unk_token",
    "sep_token",
    "pad_token",
    "cls_token",
    "mask_token",
)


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
    # (file name, sha256) of the base artifact's verified tokenizer files (FTF-0706)
    tokenizer_files: tuple[tuple[str, str], ...]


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


def _same(recorded: object, expected: str) -> bool:
    """A recorded digest is `expected` (never raises: a non-text or non-ASCII value is not)."""
    return type(recorded) is str and recorded.isascii() and hmac.compare_digest(recorded, expected)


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
    if not _same(base.tokenizer_revision, base.base_model_revision):
        raise _unresolved("tokenizer_revision_differs_from_base")
    if not _matches(_SHA256, base.chat_template_sha256):
        raise _unresolved("chat_template_digest_invalid")
    if not _matches(_LICENSE, base.license_id):
        raise _unresolved("license_id_missing")
    digests = base.tokenizer_files
    if (
        type(digests) is not tuple
        or [row[0] for row in digests if type(row) is tuple and len(row) == 2]
        != list(TOKENIZER_FILES)
        or not all(_matches(_SHA256, row[1]) for row in digests)
    ):
        raise _unresolved("base_tokenizer_digests_invalid")


BASE_FACTS_SCHEMA: Final = "ftf.base_facts.v1"
_FACT_FIELDS: Final = (
    "trainable_artifact_id",
    "base_model_revision",
    "weights_digest",
    "base_manifest_sha256",
    "tokenizer_revision",
    "chat_template_sha256",
    "license_id",
)
_FACT_KEYS: Final = frozenset({"schema", *_FACT_FIELDS, "tokenizer_files", "license_acceptance"})


def base_refs_from_facts(facts: object) -> BaseRefs:
    """The `BaseRefs` a recorded `ftf.base_facts.v1` document holds, every value checked. An
    absent record is `base_unresolved`/`base_facts_missing`; one with a key missing, added or of
    the wrong shape is `base_unresolved`/`base_facts_incomplete`; the license acceptance the
    organization gave at prepare must be there (`base_license_acceptance_missing`)."""
    if facts is None:
        raise _unresolved("base_facts_missing")
    if (
        type(facts) is not dict
        or set(facts) != _FACT_KEYS
        or facts["schema"] != BASE_FACTS_SCHEMA
        or type(facts["tokenizer_files"]) is not list
        or not all(type(row) is list and len(row) == 2 for row in facts["tokenizer_files"])
    ):
        raise _unresolved("base_facts_incomplete")
    acceptance = facts["license_acceptance"]
    if (
        type(acceptance) is not dict
        or set(acceptance) != {"accepted_by", "accepted_at"}
        or not all(type(v) is str and v for v in acceptance.values())
    ):
        raise _unresolved("base_license_acceptance_missing")
    refs = BaseRefs(
        **{name: facts[name] for name in _FACT_FIELDS},
        tokenizer_files=tuple((row[0], row[1]) for row in facts["tokenizer_files"]),
    )
    _check_base(refs)
    return refs


def base_facts(
    base: BaseRefs, *, license_accepted_by: str, license_accepted_at: str
) -> dict[str, Any]:
    """The `ftf.base_facts.v1` record of `base` and the organization's license acceptance (who
    and when, as the artifact row holds them), checked as `base_refs_from_facts` reads it."""
    facts: dict[str, Any] = {
        "schema": BASE_FACTS_SCHEMA,
        **{name: getattr(base, name) for name in _FACT_FIELDS},
        "tokenizer_files": [list(row) for row in base.tokenizer_files],
        "license_acceptance": {
            "accepted_by": license_accepted_by,
            "accepted_at": license_accepted_at,
        },
    }
    base_refs_from_facts(facts)
    return facts


def _differs(reason: str) -> PackagingError:
    return PackagingError("tokenizer_differs_from_base", reason)


def _token_ids(body: bytes) -> dict[str, int]:
    """Every token of a `tokenizer.json` with its id: the model's vocabulary and the added
    tokens. A document it cannot read that way raises `ValueError`."""
    document = json.loads(body.decode("utf-8"))
    vocabulary = document["model"]["vocab"]
    if type(vocabulary) is list:  # a Unigram model lists [token, score]; the index is the id
        pairs = [(row[0], index) for index, row in enumerate(vocabulary)]
    else:
        pairs = list(vocabulary.items())
    pairs += [(added["content"], added["id"]) for added in document.get("added_tokens") or []]
    ids: dict[str, int] = {}
    for token, token_id in pairs:
        if (
            type(token) is not str
            or type(token_id) is not int
            or ids.get(token, token_id) != token_id
        ):
            raise ValueError
        ids[token] = token_id
    if not ids:
        raise ValueError
    return ids


def _token_text(value: object) -> str:
    """A special token as `tokenizer_config.json` names it: its text, or an `AddedToken` object
    with a text `content`. Anything else raises `ValueError`."""
    if type(value) is dict:
        value = value.get("content")
    if type(value) is not str:
        raise ValueError
    return value


def _config_tokens(config_body: bytes) -> tuple[dict[str, int], list[str]]:
    """What the trainer's `tokenizer_config.json` declares: every `added_tokens_decoder` token
    with its id, and the text of every special token it names (`bos_token` ... and
    `additional_special_tokens`). A document it cannot read that way raises `ValueError`."""
    document = json.loads(config_body.decode("utf-8"))
    declared = document.get("added_tokens_decoder")
    ids: dict[str, int] = {}
    for key, entry in ({} if declared is None else declared).items():
        content = entry["content"]
        if _DECIMAL.fullmatch(key) is None or type(content) is not str or content in ids:
            raise ValueError
        ids[content] = int(key)
    named: list[str] = []
    for field in SPECIAL_TOKEN_FIELDS:
        value = document.get(field)
        if value is not None:
            named.append(_token_text(value))
    extra = document.get("additional_special_tokens")
    if extra is not None:
        if type(extra) is not list:
            raise ValueError
        named += [_token_text(value) for value in extra]
    return ids, named


def _check_trainer_tokenizer(base_body: bytes, trainer_body: bytes, config_body: bytes) -> None:
    """The tokenizer the trainer saved assigns every base token its base id and adds no id; every
    added token its `tokenizer_config.json` declares is a base token with its base id, and every
    special token it names is a base token."""
    try:
        base_ids = _token_ids(base_body)
        trainer_ids = _token_ids(trainer_body)
        declared, named = _config_tokens(config_body)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
        raise _differs("tokenizer_vocabulary_unreadable") from None
    known = set(base_ids.values())
    if set(trainer_ids.values()) - known or set(declared.values()) - known:
        raise _differs("trainer_tokenizer_adds_a_token_id")
    if trainer_ids != base_ids or any(base_ids.get(t) != i for t, i in declared.items()):
        raise _differs("trainer_tokenizer_remaps_a_token")
    if any(text not in base_ids for text in named):
        raise _differs("trainer_tokenizer_names_a_token_the_base_lacks")


def _base_tokenizer(
    job_directory: Path, base: BaseRefs
) -> tuple[tuple[tuple[str, int, str], ...], bytes]:
    """The base artifact's verified tokenizer files as (name, size, sha256), read from the job's
    base directory, and the bytes of its `tokenizer.json`."""
    directory = job_directory / "base"
    bodies: dict[str, bytes] = {}
    try:
        plain = directory.is_dir() and not directory.is_symlink()
        current = base_manifest_sha256(directory) if plain else None
        for name, _sha in base.tokenizer_files:
            bodies[name] = (directory / name).read_bytes()
    except (AxolotlRunError, OSError):  # a link, an absent tokenizer file, an unreadable base
        current = None
    if not _same(current, base.base_manifest_sha256):
        raise PackagingError(
            "base_differs_from_publication", "base_directory_is_not_the_published_one"
        )
    rows = []
    for name, sha in base.tokenizer_files:
        if not _same(hashlib.sha256(bodies[name]).hexdigest(), sha):
            raise _unresolved("base_tokenizer_file_is_not_the_verified_one")
        rows.append((name, len(bodies[name]), sha))
    return tuple(rows), bodies["tokenizer.json"]


def _read_publication(job_directory: Path, training_config_sha256: str) -> tuple[Any, bytes]:
    path = job_directory / "publication.json"
    try:
        if path.is_symlink() or not path.is_file():
            raise OSError
        body = path.read_bytes()
        document = json.loads(body.decode("ascii"))
    except (OSError, ValueError, RecursionError):
        raise PackagingError("publication_unreadable", "no_readable_publication") from None
    recorded = document.get("training_config_sha256") if type(document) is dict else None
    if not _same(recorded, training_config_sha256):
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
        raise PackagingError(exc.code, exc.reason) from None
    if not _same(publication.get("base_manifest_sha256"), base.base_manifest_sha256):
        raise PackagingError(
            "base_differs_from_publication", "base_manifest_is_not_the_published_one"
        )
    if artifact_directory != job_directory / "output":
        raise PackagingError("not_the_published_artifact", "directory_is_not_the_job_output")
    current: tuple[tuple[str, int, str], ...] = ()
    try:
        usable = artifact_directory.is_dir() and not _has_symbolic_link(artifact_directory)
        if usable:
            current = _publish(artifact_directory, None).files
    except OSError:  # it vanished or became unreadable between the checks: the same refusal
        usable = False
    if not usable:
        raise PackagingError("artifact_changed_since_publication", "output_missing_or_linked")
    by_name = {name: (name, size, sha) for name, size, sha in vouched}
    if set(PACKAGED_FILES) - set(by_name) or any(
        not (artifact_directory / name).is_file() for name in PACKAGED_FILES
    ):
        raise PackagingError("artifact_file_missing", "required_file_absent")
    if sorted(current) != sorted(vouched):
        raise PackagingError("artifact_changed_since_publication", "files_differ_from_published")
    if not _same(by_name[CHAT_TEMPLATE_FILE][2], base.chat_template_sha256):
        raise PackagingError("chat_template_differs_from_base", "template_is_not_the_verified_one")
    base_tokenizer, base_tokenizer_body = _base_tokenizer(job_directory, base)
    trainer_bodies: dict[str, bytes] = {}
    for name in TOKENIZER_FILES:
        try:
            trainer_bodies[name] = (artifact_directory / name).read_bytes()
        except OSError:
            raise PackagingError("artifact_file_missing", "required_file_absent") from None
        if not _same(hashlib.sha256(trainer_bodies[name]).hexdigest(), by_name[name][2]):
            raise PackagingError(
                "artifact_changed_since_publication", "files_differ_from_published"
            )
    _check_trainer_tokenizer(
        base_tokenizer_body,
        trainer_bodies["tokenizer.json"],
        trainer_bodies["tokenizer_config.json"],
    )
    from_base = {name: (name, size, sha) for name, size, sha in base_tokenizer}
    sources = {name: job_directory / "base" for name in from_base}
    packaged = tuple(from_base.get(name, by_name[name]) for name in PACKAGED_FILES)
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
        "tokenizer": {
            "revision": base.tokenizer_revision,
            "source": "base_artifact",
            "files": [list(row) for row in base_tokenizer],
        },
        "trainer_saved_tokenizer": {
            "files": [list(by_name[name]) for name in TOKENIZER_FILES],
            "token_ids_identical_to_base": True,
        },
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
            PackagedFile(
                name=name, size=size, sha256=sha, path=sources.get(name, artifact_directory) / name
            )
            for name, size, sha in packaged
        ),
        document=MappingProxyType(document),
        manifest_bytes=json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii"),
        manifest_sha256=digest,
        weights_digest=weights_digest,
    )
