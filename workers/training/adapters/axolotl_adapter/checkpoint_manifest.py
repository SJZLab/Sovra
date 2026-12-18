"""Checkpoint hash manifest and full-resume eligibility (FTF-0713-P1;
FINE_TUNING_FACTORY_RELEASE_1.md Sections 13-17, 68, 70, 77, 81; AF-09, AF-18).

`build_manifest` builds, for one run's publication, a manifest that binds every identity a resume
depends on, and judges each checkpoint's full-resume eligibility from the files AS PUBLISHED -- the
names, sizes and sha256 the supervisor hashed after its content check -- never from anything the
trainer claims:

- model: the base model directory's manifest sha256 (`base_manifest_sha256`, FTF-0708-P1), and the
  installed engine's component lock sha256 and dependency tuple;
- data: each compiled dataset file's role, split-manifest identity (`role_sha256`), file sha256,
  row and token counts. Only the `train` and `validation` roles may be listed; any other role -- a
  held-out split (`final_qualification`, ...) -- is refused (`ManifestError`, Law 12): held-out data
  never enters the manifest inputs, as it never enters the compiled inputs;
- config: the FTF-0701 training config sha256 and the compiled engine config sha256;
- state: per checkpoint, every published file (name, size, sha256) and the dataloader position a
  resume restores -- the checkpoint's global step, the seed, and the facts that make the order
  reproducible from them (no sample packing, no dataloader workers);
- hashes: the manifest's own canonical sha256 (`manifest_sha256`), recorded on the receipt.

A checkpoint is `full_resume_eligible` only when every file a resume restores is published:
the adapter (`adapter_model.safetensors`, `adapter_config.json`), the optimizer (`optimizer.pt`),
the scheduler (`scheduler.pt`), the RNG state (`rng_state.pth`), the trainer state with the
dataloader position (`trainer_state.json`) and the training arguments (`training_args.bin`), and
the dataloader order is reproducible from the recorded seed and step. Otherwise it is not, with
one typed reason per missing piece (`adapter_missing`, `optimizer_state_missing`,
`scheduler_state_missing`, `rng_state_missing`, `trainer_state_missing`,
`training_arguments_missing`, `dataloader_order_not_reproducible`). The final artifact is an
adapter-only publication: valid, and never eligible (`adapter_only`).

`resume_eligibility` reads a publication document (the supervisor's `publication.json`) and never
raises: a checkpoint is eligible only when the manifest is present, whole, unedited, the
publication's own, and its entry for that step is what `build_manifest` would judge from the files
it lists. Otherwise it is not eligible, with one reason:

- `manifest_absent`: no manifest of this schema (an older publication);
- `manifest_tampered`: its recorded sha256 is not the sha256 of its content;
- `manifest_partial`: a section is missing or extra, or its shape cannot be read;
- `manifest_differs_from_publication`: its identities or the checkpoint's files are not the ones
  the publication records;
- `checkpoint_not_in_manifest`: it does not list the step exactly once;
- `manifest_inconsistent`: the entry's eligibility is not the one its own files and dataloader
  position give (a hand-made entry claiming more than it lists);
- else the entry's own reasons (`optimizer_state_missing`, ...).

The supervisor's `trusted_resume_checkpoint` calls it before any resume (`resume_incompatible`).
The manifest is not signed (the signed manifest and its database pointer are FTF-0712): it detects
an edit that does not also rewrite the manifest and its hash; the receipt's `manifest_sha256` is
what a caller keeps to detect one that does.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

__all__ = [
    "MANIFEST_SCHEMA",
    "ManifestError",
    "PublishedManifest",
    "build_manifest",
    "checkpoint_entry",
    "manifest_sha256",
    "published_artifact",
    "resume_eligibility",
]

MANIFEST_SCHEMA: Final = "ftf.checkpoint_manifest.v1"
# roles that may enter a manifest: the compiled training inputs, never a held-out split (Law 12)
_ALLOWED_ROLES: Final = frozenset({"train", "validation"})
# file a full resume restores -> the reason a checkpoint without it is not eligible
_RESUME_FILES: Final = MappingProxyType(
    {
        "adapter_model.safetensors": "adapter_missing",
        "adapter_config.json": "adapter_missing",
        "optimizer.pt": "optimizer_state_missing",
        "scheduler.pt": "scheduler_state_missing",
        "rng_state.pth": "rng_state_missing",
        "trainer_state.json": "trainer_state_missing",
        "training_args.bin": "training_arguments_missing",
    }
)
# every section of a whole manifest
_SECTIONS: Final = frozenset(
    {"schema", "model", "data", "config", "checkpoints", "artifact", "manifest_sha256"}
)
# identities the publication records beside the manifest; the manifest's must be the same
_PUBLICATION_IDENTITIES: Final = (
    "training_config_sha256",
    "config_sha256",
    "component_lock_sha256",
    "base_manifest_sha256",
)


class ManifestError(Exception):
    """The manifest cannot be built (the text is the stable code and reason only)."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class PublishedManifest:
    document: Mapping[str, Any]
    sha256: str


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def manifest_sha256(document: Mapping[str, Any]) -> str:
    """The sha256 of a manifest's canonical JSON, without its own `manifest_sha256` field."""
    body = dict(document)
    body.pop("manifest_sha256", None)
    return hashlib.sha256(_canonical(body)).hexdigest()


def _order_reproducible(config: Mapping[str, Any]) -> bool:
    return (
        type(config.get("seed")) is int
        and config.get("sample_packing") is False
        and config.get("dataloader_num_workers") == 0
    )


def _checkpoint_entry(
    step: int, files: Iterable[Sequence[Any]], config: Mapping[str, Any]
) -> dict[str, Any]:
    listed = sorted([name, size, sha] for name, size, sha in files)
    missing = _RESUME_FILES.keys() - {name for name, _size, _sha in listed}
    reasons = sorted({_RESUME_FILES[name] for name in missing})
    if not _order_reproducible(config):
        reasons.append("dataloader_order_not_reproducible")
    return {
        "step": step,
        "files": listed,
        "dataloader_position": {
            "global_step": step,
            "seed": config.get("seed"),
            "sample_packing": config.get("sample_packing"),
            "dataloader_num_workers": config.get("dataloader_num_workers"),
        },
        "full_resume_eligible": not reasons,
        "not_eligible_reasons": reasons,
    }


def checkpoint_entry(
    step: int, files: Iterable[Sequence[Any]], config: Mapping[str, Any]
) -> dict[str, Any]:
    """FTF-0712-P3: one checkpoint's manifest entry, exactly as `build_manifest` writes it, from
    the files as hashed -- what the in-run publisher signs into the checkpoint's manifest."""
    return _checkpoint_entry(step, files, config)


def build_manifest(
    *,
    training_config_sha256: str,
    config_sha256: str,
    component_lock_sha256: str,
    dependency_tuple: Mapping[str, str],
    base_manifest_sha256: str,
    datasets: Sequence[Any],
    config: Mapping[str, Any],
    checkpoints: Sequence[tuple[int, Iterable[tuple[str, int, str]]]],
    artifact: Iterable[tuple[str, int, str]],
) -> PublishedManifest:
    """See the module docstring. `datasets` are the compiled dataset files (role, role_sha256,
    path, sha256, rows, tokens, supervised_tokens); `checkpoints` are (step, published files)."""
    data = []
    for item in datasets:
        if item.role not in _ALLOWED_ROLES:
            raise ManifestError("held_out_data_refused", "only_train_and_validation_roles")
        data.append(
            {
                "role": item.role,
                "role_sha256": item.role_sha256,
                "file": item.path.name,
                "sha256": item.sha256,
                "rows": item.rows,
                "tokens": item.tokens,
                "supervised_tokens": item.supervised_tokens,
            }
        )
    document: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "model": {
            "base_manifest_sha256": base_manifest_sha256,
            "component_lock_sha256": component_lock_sha256,
            "dependency_tuple": dict(sorted(dependency_tuple.items())),
        },
        "data": sorted(data, key=lambda d: d["role"]),
        "config": {
            "training_config_sha256": training_config_sha256,
            "config_sha256": config_sha256,
        },
        "checkpoints": [
            _checkpoint_entry(step, files, config)
            for step, files in sorted(checkpoints, key=lambda c: c[0])
        ],
        "artifact": {
            "files": sorted([name, size, sha] for name, size, sha in artifact),
            "full_resume_eligible": False,
            "not_eligible_reasons": ["adapter_only"],
        },
    }
    digest = manifest_sha256(document)
    document["manifest_sha256"] = digest
    return PublishedManifest(document=MappingProxyType(document), sha256=digest)


def _not_whole(publication: Mapping[str, Any], manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """Why the manifest is not the whole, unedited manifest of this publication (else `()`)."""
    if manifest.get("manifest_sha256") != manifest_sha256(manifest):
        return ("manifest_tampered",)
    if set(manifest) != _SECTIONS:
        return ("manifest_partial",)
    identities = {**manifest["model"], **manifest["config"]}
    if any(publication.get(name) != identities[name] for name in _PUBLICATION_IDENTITIES):
        return ("manifest_differs_from_publication",)
    return ()


def _judge(
    publication: Mapping[str, Any], manifest: Mapping[str, Any], step: int
) -> tuple[str, ...]:
    refusal = _not_whole(publication, manifest)
    if refusal:
        return refusal
    entries = [entry for entry in manifest["checkpoints"] if entry["step"] == step]
    if len(entries) != 1:
        return ("checkpoint_not_in_manifest",)
    entry = entries[0]
    published = [c["files"] for c in publication["checkpoints"] if c["step"] == step]
    if len(published) != 1 or sorted(list(f) for f in published[0]) != entry["files"]:
        return ("manifest_differs_from_publication",)
    if entry != _checkpoint_entry(step, entry["files"], entry["dataloader_position"]):
        return ("manifest_inconsistent",)
    return tuple(entry["not_eligible_reasons"])


def resume_eligibility(publication: Mapping[str, Any], step: int) -> tuple[bool, tuple[str, ...]]:
    """Whether the published `checkpoint-<step>` may claim an exact resume, and why not (see the
    module docstring). Never raises: a manifest it cannot read is `manifest_partial`."""
    if not isinstance(publication, Mapping):
        return False, ("manifest_absent",)
    manifest = publication.get("manifest")
    if not isinstance(manifest, Mapping) or manifest.get("schema") != MANIFEST_SCHEMA:
        return False, ("manifest_absent",)
    try:
        reasons = _judge(publication, manifest, step)
    except (AttributeError, KeyError, TypeError, ValueError):
        reasons = ("manifest_partial",)
    return not reasons, reasons


def _artifact_refusal(publication: Mapping[str, Any], manifest: Mapping[str, Any]) -> str | None:
    refusal = _not_whole(publication, manifest)
    if refusal:
        return refusal[0]
    if any(item["role"] not in _ALLOWED_ROLES for item in manifest["data"]):
        raise ManifestError("held_out_data_refused", "manifest_lists_a_held_out_role")
    entry = manifest["artifact"]
    if sorted(list(f) for f in publication["artifact"]["files"]) != entry["files"]:
        return "manifest_differs_from_publication"
    adapter_only = {
        "files": entry["files"],
        "full_resume_eligible": False,
        "not_eligible_reasons": ["adapter_only"],
    }
    if entry != adapter_only or type(entry["full_resume_eligible"]) is not bool:
        return "manifest_inconsistent"
    return None


def _row(name: object, size: object, sha: object) -> tuple[str, int, str]:
    if type(name) is not str or type(size) is not int or type(sha) is not str:
        raise TypeError
    return name, size, sha


def published_artifact(publication: object) -> tuple[tuple[str, int, str], ...]:
    """The final artifact's files (name, size, sha256) as the publication's manifest vouches for
    them (FTF-0715-P1, for packaging): the manifest is present, whole, unedited and the
    publication's own (the reasons of `resume_eligibility`), it lists only train and validation
    data, its artifact files are the publication's, and the artifact is recorded adapter-only and
    never full-resume eligible. Anything else raises `ManifestError`: `held_out_data_refused` for
    a held-out role (Law 12), else code `manifest_refused` with that reason."""
    manifest = publication.get("manifest") if isinstance(publication, Mapping) else None
    if not isinstance(manifest, Mapping) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError("manifest_refused", "manifest_absent")
    try:
        refusal = _artifact_refusal(publication, manifest)  # type: ignore[arg-type]
        files = tuple(_row(*row) for row in manifest["artifact"]["files"])
    except (AttributeError, KeyError, TypeError, ValueError):
        refusal, files = "manifest_partial", ()
    if refusal is not None:
        raise ManifestError("manifest_refused", refusal)
    return files
