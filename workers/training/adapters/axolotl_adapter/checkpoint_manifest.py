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

`resume_eligibility` reads a publication document (the supervisor's `publication.json`): an older
publication without a manifest is not eligible (`manifest_absent`), never an error and never
eligible; a manifest whose recorded sha256 does not match its own content is not eligible
(`manifest_tampered`).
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
    "manifest_sha256",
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
    step: int, files: Iterable[tuple[str, int, str]], config: Mapping[str, Any]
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


def resume_eligibility(publication: Mapping[str, Any], step: int) -> tuple[bool, tuple[str, ...]]:
    """Whether the published `checkpoint-<step>` may claim an exact resume, and why not. The
    missing-file reasons are re-derived from the published file names, never only read from the
    manifest's own flag."""
    if not isinstance(publication, Mapping):
        return False, ("manifest_absent",)
    manifest = publication.get("manifest")
    if not isinstance(manifest, Mapping) or manifest.get("schema") != MANIFEST_SCHEMA:
        return False, ("manifest_absent",)
    if manifest.get("manifest_sha256") != manifest_sha256(manifest):
        return False, ("manifest_tampered",)
    published = {
        c.get("step"): [list(f) for f in c.get("files", [])]
        for c in publication.get("checkpoints", [])
        if isinstance(c, Mapping)
    }
    for entry in manifest.get("checkpoints", []):
        if not isinstance(entry, Mapping) or entry.get("step") != step:
            continue
        if sorted(published.get(step, [])) != entry.get("files"):
            return False, ("manifest_differs_from_publication",)
        missing = _RESUME_FILES.keys() - {f[0] for f in published[step]}
        reasons = tuple(
            sorted(set(entry.get("not_eligible_reasons", ())) | {_RESUME_FILES[n] for n in missing})
        )
        return entry.get("full_resume_eligible") is True and not reasons, reasons
    return False, ("checkpoint_not_in_manifest",)
