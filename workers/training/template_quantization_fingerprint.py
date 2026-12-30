"""The template and quantization fingerprint of a prepared job (FTF-H014-P2;
FINE_TUNING_FACTORY_RELEASE_1.md Sections 16, 17, 19).

One sha256 over what decides how the trainer tokenizes and loads the model, recorded by
`training-job prepare` (through `compile_axolotl_inputs`) in the prepared-job record
(`<job>/axolotl/compiled.json`, under its inputs digest) and recomputed before `training-job run`
starts a run or a resume. A job whose chat template or quantization changed after it was prepared
is refused (`template_or_quantization_changed`) and never trained.

The fingerprint is the sha256 of the canonical JSON of `fingerprint_inputs`:

  - `chat_template_sha256`: the sha256 of the base's own `tokenizer_config.json` `chat_template`
    (the FTF-0306 / FTF-0707 digest; None when the file has none), read from the job's base
    directory;
  - `tokenizer_revision`: the pinned tokenizer revision of the resolved training configuration,
    recorded beside the fingerprint (and, when base facts are recorded, required to be theirs,
    which bind it to the tokenizer files' digests). The revision is a name, so the run takes
    the recorded one; the tokenizer content it names is what the other inputs and the base
    manifest check hold;
  - `special_tokens` and `additional_special_tokens`: the special-token configuration of that
    `tokenizer_config.json` (bos / eos / unk / sep / pad / cls / mask and the additional list),
    as the FTF-0306 validator reads it;
  - `quantization`: the quantization settings handed to the trainer, exactly as the compiled
    Axolotl configuration holds them -- the adapter (method), `load_in_4bit` / `load_in_8bit`
    (bits), `bnb_4bit_quant_type`, `bnb_4bit_compute_dtype`, `bf16` / `fp16` (compute dtype) and
    `bnb_4bit_use_double_quant` (double quantization). A key the configuration does not set is
    recorded as None (the installed release's default, which the dependency tuple pins).

A tokenizer configuration that is missing, a link or unreadable is `fingerprint_unavailable`."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from app.model_versions.import_artifact_validators import (
    ImportArtifactValidationError,
    validate_tokenizer_config_json,
)

__all__ = [
    "FINGERPRINT_FORMAT",
    "QUANTIZATION_KEYS",
    "FingerprintUnavailable",
    "fingerprint_inputs",
    "same_fingerprint",
    "template_quantization_fingerprint",
]

FINGERPRINT_FORMAT: Final = "ftf.template_quantization.v1"
TOKENIZER_CONFIG: Final = "tokenizer_config.json"
# The compiled Axolotl keys that decide how the base is quantized and in which dtype it computes.
QUANTIZATION_KEYS: Final = (
    "adapter",
    "load_in_4bit",
    "load_in_8bit",
    "bnb_4bit_quant_type",
    "bnb_4bit_compute_dtype",
    "bnb_4bit_use_double_quant",
    "bf16",
    "fp16",
)


class FingerprintUnavailable(Exception):
    """The fingerprint's inputs cannot be read. `code` and `reason` are static."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"fingerprint_unavailable: {reason}")
        self.code = "fingerprint_unavailable"
        self.reason = reason


def fingerprint_inputs(
    axolotl_config: Mapping[str, Any], base_directory: Path, tokenizer_revision: str
) -> dict[str, Any]:
    """What the fingerprint covers; see the module docstring."""
    if type(tokenizer_revision) is not str or not tokenizer_revision:
        raise FingerprintUnavailable("tokenizer_revision_missing")
    path = base_directory / TOKENIZER_CONFIG
    if path.is_symlink() or not path.is_file():
        raise FingerprintUnavailable("tokenizer_config_missing")
    try:
        tokenizer = validate_tokenizer_config_json(path.read_bytes())
    except (OSError, ImportArtifactValidationError):
        raise FingerprintUnavailable("tokenizer_config_unreadable") from None
    return {
        "format": FINGERPRINT_FORMAT,
        "chat_template_sha256": tokenizer.chat_template_sha256,
        "tokenizer_revision": tokenizer_revision,
        "special_tokens": [list(pair) for pair in tokenizer.special_tokens],
        "additional_special_tokens": list(tokenizer.additional_special_tokens),
        "quantization": {key: axolotl_config.get(key) for key in QUANTIZATION_KEYS},
    }


def template_quantization_fingerprint(
    axolotl_config: Mapping[str, Any], base_directory: Path, tokenizer_revision: str
) -> str:
    """The sha256 (hex) of the canonical JSON of `fingerprint_inputs`."""
    inputs = fingerprint_inputs(axolotl_config, base_directory, tokenizer_revision)
    canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def same_fingerprint(
    recorded: str,
    axolotl_config: Mapping[str, Any],
    base_directory: Path,
    tokenizer_revision: str,
) -> bool:
    """Whether the fingerprint recomputed now is the recorded one (compared in constant time)."""
    now = template_quantization_fingerprint(axolotl_config, base_directory, tokenizer_revision)
    return hmac.compare_digest(recorded.encode("ascii"), now.encode("ascii"))
