"""Axolotl config compiler (FTF-R003-P1; FINE_TUNING_FACTORY_RELEASE_1.md Sections 15-17, 68.2-68.4,
77.3 and Section 78.1 items 2-4).

Refined from the packet path `services/training-worker/trainers/axolotl/config_compiler.py` to
`workers/training/adapters/axolotl_adapter/` (Control-plane ruling 1, mirroring the Inspect AI
adapter). Axolotl is the reused training engine (docs/architecture/REFERENCE_REPOSITORIES.md): the
Factory owns this adapter around it, never the trainer itself.

`compile_axolotl_inputs` turns one prepared training job into Axolotl's inputs, in the job's own
directory, in a fixed order:

  1. integrity: the FTF-0701 `ResolvedTrainingConfig` still hashes to its `config_sha256`, and the
     FTF-0706 prepared job directory is the one named by that hash;
  2. data roles (Law 12): exactly one `train` and one `validation` split. A held-out role
     (`final_qualification`, `heldout_test`, `development_eval`) is `final_data_refused` before a
     single conversation is read. A split's identity is never taken from the caller: the worker
     computes it (`immutable_split_manifest.role_sha256`) from the split's served assignment rows
     and requires it to equal the `*_role_sha256` the frozen split manifest recorded in the
     resolved config (and the caller's declared value, which is only cross-checked); the rows'
     count and the conversations' count must both be the manifest's count;
  3. tensors: every conversation goes through FTF-0707's ONE renderer
     (`ChatRenderer.build_training_example`, the trainer input path the chat-template preflight
     proved), and the resulting `input_ids` / `attention_mask` / `labels` rows are what Axolotl
     trains on. Axolotl's own loader uses a dataset that already has those three columns as-is
     (`axolotl.utils.data.wrappers._is_dataset_already_tokenized`), so no Axolotl prompt strategy
     or chat template re-renders the text: the tensors the trainer receives are the ones that
     passed the mask checks (Section 78.1 item 2). Each row is re-checked here: a row with no
     supervised token is `token_mask_missing`, a label that is neither the token id nor -100 is
     `token_mask_invalid`. Row counts must equal the frozen manifest's counts;
  4. a deterministic config: an exact mapping of the typed FTF-0701 config to Axolotl keys, every
     path absolute and inside the job directory, written as canonical JSON (valid YAML) and hashed;
  5. the default-deny guard `check_axolotl_config` (enumerated keys and values only; see below);
  6. validation by the INSTALLED Axolotl release's own config schema
     (`axolotl.utils.config.validate_config`, the loader `axolotl train` runs), with telemetry off
     and the hub offline (set for the validation only, then restored: the worker process's
     environment is not changed), and the installed plugins checked; the validated result must
     still carry every emitted value (the loader did not silently change a hyperparameter) and
     must enable no tracker, hub push, plugin, remote code or launcher.

What the guard refuses (a typed `AxolotlConfigError`, static reason, never the offending value):
`remote_reference_refused` (a URL or a non-absolute model, tokenizer or dataset reference such as
a hub id), `path_not_local` (a path outside the job directory, missing, or with characters outside
`[A-Za-z0-9._/-]`), `remote_code_refused` (`trust_remote_code` not false), `hub_push_refused`,
`external_callback_refused` (wandb, mlflow, comet, trackio, tensorboard, OpenTelemetry,
`report_to`), `plugin_refused`, `cloud_launch_refused` (ray, cloud, deepspeed, fsdp launchers),
`lm_eval_integration_refused` (Axolotl's lm_eval plugin, `lm_eval_*` settings or
`do_causal_lm_eval`: evaluation is Inspect AI's, and lm-eval is excluded from the lock),
`job_path_not_bound` (`output_dir` is not exactly `<job>/output`, `dataset_prepared_path` not
exactly `<job>/prepared`), `dataset_path_not_bound` (`datasets` is not exactly
`<job>/axolotl/train.jsonl`, `test_datasets` not exactly `<job>/axolotl/validation.jsonl`),
`resume_incompatible` (`resume_from_checkpoint` is not a `<job>/output/checkpoint-N`
directory; that the checkpoint is this job's own published one is the supervisor's check before
launch), `config_key_not_allowed` (anything else not on the allow-list) and
`config_value_invalid`.

Plugins: importing the pinned release registers every plugin in the `axolotl.plugins` entry-point
group of ANY installed distribution, plus its own bundled `BUILTIN_PLUGINS`
(`ExpertParallelPlugin`, `ContextParallelPlugin`), even with no `plugins` key in the config.
`check_installed_plugins` compares that set with `PINNED_BUILTIN_PLUGINS` (the pinned release's
own two, from the `axolotl` distribution only) and refuses anything else (`plugin_refused`).

The config file is the only thing handed to the Axolotl process (FTF-R003-P2); the supervisor
re-reads it from disk, re-hashes it and re-runs `check_axolotl_config` before any launch.

The Axolotl import is lazy (only `validate_with_installed_axolotl`): the API process never imports
this package, and the default environment does not install it. Without the `axolotl` extra the
validation step is `axolotl_not_installed` with state `blocked`, never a pass.

Disclosed: QLoRA compiles to `adapter: qlora` / `load_in_4bit: true`, but bitsandbytes needs CUDA,
so a QLoRA run is BLOCKED_EXTERNAL until a GPU worker exists (FTF-R003 clause table).
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import os
import re
import sys
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from importlib import metadata
from operator import attrgetter
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from workers.data.immutable_split_manifest import AssignmentRow, role_sha256
from workers.training.chat_template_validation import (
    IGNORE_INDEX,
    ChatRenderer,
    TrainingConversation,
    TrainingExample,
)
from workers.training.template_quantization_fingerprint import (
    FingerprintUnavailable,
    template_quantization_fingerprint,
)
from workers.training.training_config_schema import (
    HELDOUT_ROLES,
    ResolvedTrainingConfig,
    verify_config_sha256,
)

__all__ = [
    "AXOLOTL_CONFIG_ERROR_CODES",
    "AXOLOTL_DISTRIBUTION",
    "AXOLOTL_PINNED_VERSION",
    "DEPENDENCY_DISTRIBUTIONS",
    "OFFLINE_ENVIRONMENT",
    "PINNED_BUILTIN_PLUGINS",
    "AxolotlConfigError",
    "AxolotlDatasetFile",
    "CompiledAxolotlInputs",
    "CompiledJob",
    "DatasetSplit",
    "check_axolotl_config",
    "check_installed_plugins",
    "compile_axolotl_inputs",
    "compile_resume_config",
    "inputs_sha256",
    "installed_dependency_tuple",
    "load_compiled_inputs",
    "same_digest",
    "validate_with_installed_axolotl",
]

AXOLOTL_DISTRIBUTION: Final = "axolotl"
AXOLOTL_PINNED_VERSION: Final = "0.21.1"
COMPILE_DIRECTORY: Final = "axolotl"
CONFIG_NAME: Final = "config.yml"
# The compile's own record of what it wrote (FTF-R003-P4): every file's sha256 and the job's
# identities. Its digest (`inputs_sha256`) is what a caller records and `load_compiled_inputs`
# requires: a manifest in the directory alone proves nothing against a rewrite of files and
# manifest together.
INPUTS_MANIFEST: Final = "compiled.json"
INPUTS_FORMAT: Final = 1
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
_RESUME_CONFIG: Final = re.compile(r"resume-[1-9][0-9]{0,9}\.yml")
STATE_FAILED: Final = "failed"
STATE_BLOCKED: Final = "blocked"

# The libraries whose versions decide what the trainer does with the config (Section 68.4).
DEPENDENCY_DISTRIBUTIONS: Final = (
    "axolotl",
    "torch",
    "transformers",
    "peft",
    "accelerate",
    "datasets",
    "trl",
    "tokenizers",
)

# Axolotl documents opt-out telemetry enabled by default (Section 78.1 item 9); the hub and the
# datasets library must never reach the network from the worker.
OFFLINE_ENVIRONMENT: Final = MappingProxyType(
    {
        "AXOLOTL_DO_NOT_TRACK": "1",
        "DO_NOT_TRACK": "1",
        "HF_HUB_OFFLINE": "1",
        "HF_DATASETS_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "WANDB_MODE": "disabled",
    }
)

AXOLOTL_CONFIG_ERROR_CODES: Final = (
    "axolotl_config_drifted",
    "axolotl_config_rejected",
    "axolotl_not_installed",
    "axolotl_version_mismatch",
    "cloud_launch_refused",
    "compile_directory_exists",
    "config_file_tampered",
    "config_key_not_allowed",
    "config_value_invalid",
    "dataset_count_mismatch",
    "dataset_identity_mismatch",
    "dataset_path_not_bound",
    "dataset_role_invalid",
    "base_modified",
    "external_callback_refused",
    "final_data_refused",
    "inputs_missing",
    "inputs_tampered",
    "hub_push_refused",
    "job_config_mismatch",
    "job_path_not_bound",
    "lm_eval_integration_refused",
    "method_not_supported",
    "path_not_local",
    "plugin_refused",
    "remote_code_refused",
    "remote_reference_refused",
    "resume_incompatible",
    "token_mask_invalid",
    "token_mask_missing",
    "training_config_integrity_failed",
)


class AxolotlConfigError(Exception):
    """A typed refusal. `reason` is static text; no config value or data ever appears in it."""

    def __init__(self, code: str, reason: str, *, state: str = STATE_FAILED) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.state = state


def _fail(code: str, reason: str) -> AxolotlConfigError:
    return AxolotlConfigError(code, reason)


def _blocked(code: str, reason: str) -> AxolotlConfigError:
    return AxolotlConfigError(code, reason, state=STATE_BLOCKED)


# -- the allow-list ------------------------------------------------------------------------------

_SAFE_PATH = re.compile(r"/[A-Za-z0-9._/-]{1,4095}")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SCHEDULERS: Final = frozenset({"cosine", "linear", "constant_with_warmup"})
_OPTIMIZERS: Final = frozenset({"adamw_torch", "adamw_torch_fused", "paged_adamw_8bit"})
_DATASET_KEYS: Final = frozenset({"path", "ds_type", "split"})

# Keys that have a specific refusal code when present in any form (exact names or prefixes).
_HUB_KEYS: Final = ("hub_", "push_dataset_to_hub", "push_to_hub")
_CALLBACK_KEYS: Final = (
    "use_wandb",
    "wandb_",
    "use_mlflow",
    "mlflow_",
    "hf_mlflow_",
    "use_comet",
    "comet_",
    "use_trackio",
    "trackio_",
    "use_tensorboard",
    "use_otel_metrics",
    "otel_",
    "report_to",
    "use_swanlab",
    "swanlab",
    "swanlab_",
)
_PLUGIN_KEYS: Final = ("plugins", "plugin_")
# Axolotl's optional lm_eval integration (the `axolotl.integrations.lm_eval` plugin, its
# `lm_eval_*` settings, and the `do_causal_lm_eval` callback). Evaluation is Inspect AI's
# (docs/architecture/REFERENCE_REPOSITORIES.md), and lm-eval is excluded from the lock.
_LM_EVAL_KEYS: Final = ("lm_eval_", "do_causal_lm_eval")


def _names_lm_eval(value: object) -> bool:
    entries = value if isinstance(value, list | tuple) else [value]
    return any(type(entry) is str and "lm_eval" in entry for entry in entries)


_LAUNCH_KEYS: Final = ("use_ray", "ray_", "cloud", "deepspeed", "fsdp", "launcher")


def _is_bool(value: object) -> bool:
    return type(value) is bool


def _is_false(value: object) -> bool:
    return value is False


def _is_true(value: object) -> bool:
    return value is True


def _int_between(low: int, high: int) -> Any:
    def check(value: object) -> bool:
        return type(value) is int and low <= value <= high

    return check


def _float_between(low: float, high: float) -> Any:
    def check(value: object) -> bool:
        return type(value) is float and math.isfinite(value) and low <= value <= high

    return check


def _one_of(allowed: frozenset[str]) -> Any:
    def check(value: object) -> bool:
        return type(value) is str and value in allowed

    return check


def _modules(value: object) -> bool:
    return (
        type(value) is list
        and 1 <= len(value) <= 32
        and all(type(m) is str and _IDENT.fullmatch(m) is not None for m in value)
        and len(set(value)) == len(value)
    )


# key -> value check. Path-valued keys are checked separately (`_PATH_KEYS`).
_VALUE_CHECKS: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "trust_remote_code": _is_false,
        "adapter": _one_of(frozenset({"lora", "qlora"})),
        "load_in_4bit": _is_bool,
        "load_in_8bit": _is_false,
        "lora_r": _int_between(1, 256),
        "lora_alpha": _int_between(1, 1024),
        "lora_dropout": _float_between(0.0, 0.5),
        "lora_target_modules": _modules,
        "sequence_len": _int_between(1, 16384),
        "sample_packing": _is_false,
        "micro_batch_size": _int_between(1, 128),
        "gradient_accumulation_steps": _int_between(1, 1024),
        "num_epochs": _int_between(1, 20),
        "learning_rate": _float_between(1e-7, 1e-3),
        "lr_scheduler": _one_of(_SCHEDULERS),
        "warmup_ratio": _float_between(0.0, 0.5),
        "optimizer": _one_of(_OPTIMIZERS),
        "weight_decay": _float_between(0.0, 1.0),
        "max_grad_norm": _float_between(1e-12, 100.0),
        "seed": _int_between(0, 2147483647),
        "gradient_checkpointing": _is_bool,
        "bf16": _is_bool,
        "fp16": _is_bool,
        "tf32": _is_false,
        "save_strategy": _one_of(frozenset({"steps"})),
        "save_steps": _int_between(1, 1000000),
        "save_total_limit": _int_between(1, 50),
        "save_safetensors": _is_true,
        "save_only_model": _is_false,
        "val_set_size": lambda v: v == 0.0 and type(v) is float,
        "eval_strategy": _one_of(frozenset({"epoch", "no"})),
        "logging_steps": _int_between(1, 1000000),
        # FTF-0708-P2: the trainer's default (true) replaces a NaN or infinite step loss with the
        # running average before logging it, so the per-step series could never show it; every
        # compiled config logs the real loss, and a config that turns the filter on is refused.
        "logging_nan_inf_filter": _is_false,
        "dataloader_num_workers": lambda v: v == 0 and type(v) is int,
        "dataset_num_proc": lambda v: v == 1 and type(v) is int,
        "auto_resume_from_checkpoints": _is_false,
        "strict": _is_true,
    }
)
# key -> (must be a directory, must be inside `<job>/axolotl/`)
_PATH_KEYS: Final[Mapping[str, tuple[bool, bool]]] = MappingProxyType(
    {
        "base_model": (True, False),
        "output_dir": (False, False),
        "dataset_prepared_path": (False, False),
        "resume_from_checkpoint": (True, False),
    }
)
# dataset list key -> the one compiled file it may name, inside `<job>/axolotl/`
_DATASET_FILES: Final = MappingProxyType(
    {"datasets": "train.jsonl", "test_datasets": "validation.jsonl"}
)
_DATASET_LIST_KEYS: Final = tuple(_DATASET_FILES)
_REQUIRED_KEYS: Final = frozenset(
    {
        "base_model",
        "output_dir",
        "dataset_prepared_path",
        "datasets",
        "test_datasets",
        "logging_nan_inf_filter",
    }
)
# path key -> the one location under `<job>/` it may name (the supervisor publishes checkpoints
# only from `<job>/output/` and empties `<job>/prepared/` around every launch)
_JOB_PATHS: Final = MappingProxyType({"output_dir": "output", "dataset_prepared_path": "prepared"})
_RESUME_CHECKPOINT = re.compile(r"checkpoint-[1-9][0-9]{0,9}")
ALLOWED_KEYS: Final = (
    frozenset(_VALUE_CHECKS) | frozenset(_PATH_KEYS) | frozenset(_DATASET_LIST_KEYS)
)


def _matches(key: str, names: tuple[str, ...]) -> bool:
    """`key` is one of `names`, or starts with one of its `..._` prefixes (case-sensitive)."""
    return key in names or key.startswith(tuple(n for n in names if n.endswith("_")))


def _refuse_unlisted(key: str, value: object) -> AxolotlConfigError:
    if _matches(key, _LM_EVAL_KEYS) or (key == "plugins" and _names_lm_eval(value)):
        return _fail("lm_eval_integration_refused", "lm_eval_integration_requested")
    if _matches(key, _HUB_KEYS):
        return _fail("hub_push_refused", "hub_push_key_present")
    if _matches(key, _CALLBACK_KEYS):
        return _fail("external_callback_refused", "external_tracking_key_present")
    if _matches(key, _PLUGIN_KEYS):
        return _fail("plugin_refused", "plugin_key_present")
    if _matches(key, _LAUNCH_KEYS) or key.startswith(("ray", "deepspeed", "fsdp")):
        return _fail("cloud_launch_refused", "launcher_key_present")
    return _fail("config_key_not_allowed", "key_not_on_allow_list")


def _check_path(value: object, job_directory: Path, *, directory: bool, inputs: bool) -> None:
    if type(value) is not str or "://" in value or not value.startswith("/"):
        raise _fail("remote_reference_refused", "reference_is_not_a_local_absolute_path")
    if _SAFE_PATH.fullmatch(value) is None or "/../" in f"{value}/" or "/./" in f"{value}/":
        raise _fail("path_not_local", "path_has_unsafe_characters")
    root = job_directory / COMPILE_DIRECTORY if inputs else job_directory
    path = Path(value)
    try:
        resolved = path.resolve(strict=directory or inputs)
    except OSError:
        raise _fail("path_not_local", "path_does_not_exist") from None
    if not resolved.is_relative_to(root.resolve()) or resolved == root.resolve():
        raise _fail("path_not_local", "path_outside_job_directory")
    if directory and not resolved.is_dir():
        raise _fail("path_not_local", "path_is_not_a_directory")
    if inputs and not resolved.is_file():
        raise _fail("path_not_local", "dataset_is_not_a_file")


def check_axolotl_config(config: object, job_directory: Path) -> None:
    """Default-deny guard over an Axolotl config document: only enumerated keys, each with an
    enumerated or bounded value, every path a local absolute path inside the job directory."""
    if type(config) is not dict or any(type(k) is not str for k in config):
        raise _fail("config_value_invalid", "config_is_not_a_string_keyed_mapping")
    for key in sorted(config):
        if key not in ALLOWED_KEYS:
            raise _refuse_unlisted(key, config[key])
    if config.get("trust_remote_code", False) is not False:
        raise _fail("remote_code_refused", "trust_remote_code_enabled")
    if _REQUIRED_KEYS - config.keys():
        raise _fail("config_value_invalid", "required_key_missing")
    for key in sorted(_PATH_KEYS.keys() & config.keys()):
        directory, inputs = _PATH_KEYS[key]
        _check_path(config[key], job_directory, directory=directory, inputs=inputs)
    for key, name in _JOB_PATHS.items():
        if config[key] != str(job_directory / name):
            raise _fail("job_path_not_bound", "path_is_not_the_job_location_for_its_key")
    for key in sorted(config.keys() & set(_DATASET_LIST_KEYS)):
        entries = config[key]
        if type(entries) is not list or len(entries) != 1:
            raise _fail("config_value_invalid", "dataset_list_must_hold_one_entry")
        for entry in entries:
            if type(entry) is not dict or any(type(k) is not str for k in entry):
                raise _fail("config_value_invalid", "dataset_entry_is_not_a_mapping")
            for sub in sorted(entry):
                if sub not in _DATASET_KEYS:
                    raise _fail("config_key_not_allowed", "dataset_key_not_on_allow_list")
            if entry.get("ds_type") != "json" or entry.get("split") != "train":
                raise _fail("config_value_invalid", "dataset_must_be_local_json")
            _check_path(entry.get("path"), job_directory, directory=False, inputs=True)
            bound = job_directory / COMPILE_DIRECTORY / _DATASET_FILES[key]
            if entry.get("path") != str(bound):
                raise _fail("dataset_path_not_bound", "dataset_is_not_the_compiled_split_file")
    if "resume_from_checkpoint" in config:
        resume = Path(config["resume_from_checkpoint"])
        if (
            resume.parent != job_directory / "output"
            or _RESUME_CHECKPOINT.fullmatch(resume.name) is None
        ):
            raise _fail("resume_incompatible", "resume_is_not_a_checkpoint_of_this_job")
    for key in sorted(_VALUE_CHECKS.keys() & config.keys()):
        if not _VALUE_CHECKS[key](config[key]):
            raise _fail("config_value_invalid", "value_outside_enumerated_range")
    if config.get("adapter") == "qlora" and config.get("load_in_4bit") is not True:
        raise _fail("config_value_invalid", "qlora_requires_4bit_load")
    if config.get("adapter") == "lora" and config.get("load_in_4bit", False) is not False:
        raise _fail("config_value_invalid", "lora_must_not_load_in_4bit")
    if config.get("bf16") is True and config.get("fp16") is True:
        raise _fail("config_value_invalid", "bf16_and_fp16_both_enabled")


# -- data ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DatasetSplit:
    """One mounted split: its role, the identity the caller declares for it, its canonical
    conversations (FTF-0506 documents, as `prepare_training_job` validated them) and the split's
    served assignment rows (FTF-0519 `load_training_split`: record id, record and normalized
    hashes, group id). The declared identity is never trusted: the compiler computes
    `role_sha256(rows)` and binds THAT to the frozen manifest's `*_role_sha256`."""

    role: str
    role_sha256: str
    conversations: Iterable[TrainingConversation]
    rows: Sequence[AssignmentRow] = ()


@dataclass(frozen=True)
class AxolotlDatasetFile:
    role: str
    role_sha256: str
    path: Path
    sha256: str
    rows: int
    tokens: int
    supervised_tokens: int


@dataclass(frozen=True)
class CompiledAxolotlInputs:
    """What the compiler produced, all inside `<job>/axolotl/` except the paths it references."""

    directory: Path
    config_path: Path
    config: Mapping[str, Any]
    config_sha256: str
    training_config_sha256: str
    datasets: tuple[AxolotlDatasetFile, ...]
    effective_hyperparameters: Mapping[str, Any]
    dependency_tuple: Mapping[str, str]


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _check_example(example: TrainingExample, max_seq_length: int) -> tuple[int, int]:
    """Re-checks one trainer row against the renderer's own assistant mask: a token is supervised
    (label = token id) exactly where the mask marks an assistant token, and ignored (-100)
    everywhere else. A supervised non-assistant token (labels = input_ids, a supervised prompt)
    or a row with no supervised token is `token_mask_missing`; any other mismatch is
    `token_mask_invalid`."""
    ids, labels, mask = example.input_ids, example.labels, example.assistant_mask
    if (
        not ids
        or len(labels) != len(ids)
        or len(mask) != len(ids)
        or len(ids) > max_seq_length
        or any(type(t) is not int or t < 0 for t in ids)
    ):
        raise _fail("token_mask_invalid", "labels_do_not_align_with_input_ids")
    supervised = 0
    for token, label, marked in zip(ids, labels, mask, strict=True):
        if marked not in _MASK_VALUES or type(marked) is not int:
            raise _fail("token_mask_invalid", "assistant_mask_is_not_binary")
        if marked:
            if label != token:
                raise _fail("token_mask_invalid", "assistant_token_not_supervised_as_itself")
            supervised += 1
        elif label != IGNORE_INDEX:
            raise _fail("token_mask_missing", "non_assistant_token_is_supervised")
    if supervised == 0:
        raise _fail("token_mask_missing", "row_has_no_supervised_token")
    return len(ids), supervised


_MASK_VALUES: Final = frozenset({0, 1})


def _write_split(
    renderer: ChatRenderer,
    split: DatasetSplit,
    path: Path,
    *,
    max_seq_length: int,
) -> AxolotlDatasetFile:
    digest = hashlib.sha256()
    rows = tokens = supervised = 0
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        for conversation in split.conversations:
            example = renderer.build_training_example(conversation, max_seq_length=max_seq_length)
            length, labelled = _check_example(example, max_seq_length)
            line = (
                _canonical(
                    {
                        "input_ids": list(example.input_ids),
                        "attention_mask": [1] * length,
                        "labels": list(example.labels),
                    }
                )
                + "\n"
            ).encode("ascii")
            handle.write(line)
            digest.update(line)
            rows += 1
            tokens += length
            supervised += labelled
    return AxolotlDatasetFile(
        role=split.role,
        role_sha256=split.role_sha256,
        path=path,
        sha256=digest.hexdigest(),
        rows=rows,
        tokens=tokens,
        supervised_tokens=supervised,
    )


_SPLIT_ROLES: Final = frozenset({"train", "validation"})


def _ordered_splits(
    splits: Sequence[DatasetSplit], server: Mapping[str, Any]
) -> tuple[DatasetSplit, DatasetSplit]:
    by_role: dict[str, DatasetSplit] = {}
    for split in splits:
        role = split.role
        if type(role) is not str:
            raise _fail("dataset_role_invalid", "split_role_is_not_a_string")
        if role in HELDOUT_ROLES:
            raise _fail("final_data_refused", "held_out_split_never_mounted_for_training")
        if role not in _SPLIT_ROLES:
            raise _fail("dataset_role_invalid", "split_role_not_train_or_validation")
        if by_role.setdefault(role, split) is not split:
            raise _fail("dataset_role_invalid", "split_role_given_twice")
    if _SPLIT_ROLES - by_role.keys():
        raise _fail("dataset_role_invalid", "train_and_validation_splits_required")
    bound = {role: _bound_split(by_role[role], server) for role in ("train", "validation")}
    return bound["train"], bound["validation"]


_ROLE_OF: Final = attrgetter("role")


def same_digest(value: object, digest: str) -> bool:
    """`value` is exactly the hex digest `digest` (a str, byte for byte: no case or whitespace
    tolerance); anything else, of any type, is not."""
    return type(value) is str and value.isascii() and hmac.compare_digest(value, digest)


def _bound_split(split: DatasetSplit, server: Mapping[str, Any]) -> DatasetSplit:
    """The split with the identity the worker computed from its served rows (never the declared
    one): every row is an `AssignmentRow` of this role, as many as the frozen count, hashing to
    the frozen `*_role_sha256`; a declared identity that differs is refused, never overridden."""
    rows = split.rows
    if type(rows) not in (list, tuple) or not all(type(r) is AssignmentRow for r in rows):
        raise _fail("dataset_identity_mismatch", "split_rows_are_not_assignment_rows")
    if set(map(_ROLE_OF, rows)) - {split.role}:
        raise _fail("dataset_identity_mismatch", "split_row_has_another_role")
    if len(rows) != server[f"{split.role}_count"]:
        raise _fail("dataset_count_mismatch", "rows_differ_from_frozen_manifest_count")
    computed = role_sha256(rows)
    if not same_digest(server[f"{split.role}_role_sha256"], computed):
        raise _fail("dataset_identity_mismatch", "split_differs_from_frozen_manifest")
    if not same_digest(split.role_sha256, computed):
        raise _fail("dataset_identity_mismatch", "declared_identity_differs_from_rows")
    return split


# -- the mapping ---------------------------------------------------------------------------------


def _float(text: object) -> float:
    return float(Decimal(str(text)))


_QUANTIZED: Final = MappingProxyType({"lora": False, "qlora": True})


def _axolotl_config(
    doc: Mapping[str, Any],
    *,
    job_directory: Path,
    base_directory: Path,
    train_path: Path,
    validation_path: Path,
    resume_from: Path | None,
) -> dict[str, Any]:
    hyper, adapter, precision = doc["hyperparameters"], doc["adapter"], doc["precision"]
    method = doc["method"]
    quantized = _QUANTIZED[method]
    config: dict[str, Any] = {
        "base_model": str(base_directory),
        "trust_remote_code": False,
        "adapter": method,
        "load_in_4bit": quantized,
        "load_in_8bit": False,
        "lora_r": int(adapter["lora_rank"]),
        "lora_alpha": int(adapter["lora_alpha"]),
        "lora_dropout": _float(adapter["lora_dropout"]),
        "lora_target_modules": list(adapter["target_modules"]),
        "sequence_len": int(hyper["max_seq_length"]),
        "sample_packing": False,
        "micro_batch_size": int(hyper["micro_batch_size"]),
        "gradient_accumulation_steps": int(hyper["gradient_accumulation_steps"]),
        "num_epochs": int(hyper["epochs"]),
        "learning_rate": _float(hyper["learning_rate"]),
        "lr_scheduler": str(hyper["scheduler"]),
        "warmup_ratio": _float(hyper["warmup_ratio"]),
        "optimizer": str(hyper["optimizer"]),
        "weight_decay": _float(hyper["weight_decay"]),
        "max_grad_norm": _float(hyper["max_grad_norm"]),
        "seed": int(hyper["seed"]),
        "gradient_checkpointing": bool(hyper["gradient_checkpointing"]),
        "bf16": precision["compute_dtype"] == "bf16",
        "fp16": precision["compute_dtype"] == "fp16",
        "tf32": False,
        "save_strategy": "steps",
        "save_steps": int(hyper["checkpoint_interval_steps"]),
        "save_total_limit": int(hyper["max_checkpoints"]),
        "save_safetensors": True,
        "save_only_model": False,
        "output_dir": str(job_directory / "output"),
        "dataset_prepared_path": str(job_directory / "prepared"),
        "datasets": [{"path": str(train_path), "ds_type": "json", "split": "train"}],
        "test_datasets": [{"path": str(validation_path), "ds_type": "json", "split": "train"}],
        "val_set_size": 0.0,
        "eval_strategy": "epoch",
        "logging_steps": 1,
        "logging_nan_inf_filter": False,
        "dataloader_num_workers": 0,
        "dataset_num_proc": 1,
        "auto_resume_from_checkpoints": False,
        "strict": True,
    }
    if resume_from is not None:
        config["resume_from_checkpoint"] = str(resume_from)
    return config


_EFFECTIVE_KEYS: Final = (
    "adapter",
    "load_in_4bit",
    "lora_r",
    "lora_alpha",
    "lora_dropout",
    "lora_target_modules",
    "sequence_len",
    "sample_packing",
    "micro_batch_size",
    "gradient_accumulation_steps",
    "num_epochs",
    "learning_rate",
    "lr_scheduler",
    "warmup_ratio",
    "optimizer",
    "weight_decay",
    "max_grad_norm",
    "seed",
    "gradient_checkpointing",
    "bf16",
    "fp16",
    "save_steps",
    "save_total_limit",
)


# -- the installed release -----------------------------------------------------------------------


_PINNED_VERSIONS: Final = frozenset({AXOLOTL_PINNED_VERSION})
# The pinned release's own bundled plugins (axolotl/integrations/base.py `BUILTIN_PLUGINS`, also
# registered by the `axolotl` distribution under the `axolotl.plugins` entry-point group). Axolotl
# loads every plugin in that group on import; any other one is refused.
PLUGIN_ENTRY_POINT_GROUP: Final = "axolotl.plugins"
_PLUGIN_OWNERS: Final = frozenset({AXOLOTL_DISTRIBUTION})
PINNED_BUILTIN_PLUGINS: Final = frozenset(
    {
        "axolotl.integrations.context_parallel.ContextParallelPlugin",
        "axolotl.integrations.expert_parallel.ExpertParallelPlugin",
    }
)


def check_installed_plugins(builtin: Iterable[str] = ()) -> None:
    """Every plugin the installed release would load without a `plugins` key -- the entry points
    of the `axolotl.plugins` group (each must come from the `axolotl` distribution) and, when
    given, the release's own `get_builtin_plugins()` -- must be one of `PINNED_BUILTIN_PLUGINS`."""
    for point in metadata.entry_points(group=PLUGIN_ENTRY_POINT_GROUP):
        owner = point.dist.name if point.dist is not None else None
        name = point.value.replace(":", ".")
        if owner not in _PLUGIN_OWNERS or name not in PINNED_BUILTIN_PLUGINS:
            raise _fail("plugin_refused", "installed_plugin_not_a_pinned_builtin")
    for name in builtin:
        if name not in PINNED_BUILTIN_PLUGINS:
            raise _fail("plugin_refused", "installed_plugin_not_a_pinned_builtin")


def installed_dependency_tuple() -> dict[str, str]:
    """The installed versions of the libraries that decide the run (Section 68.4), plus Python.
    A missing distribution is `axolotl_not_installed` (state `blocked`), never a guessed value."""
    versions = {"python": ".".join(str(part) for part in sys.version_info[:3])}
    for name in DEPENDENCY_DISTRIBUTIONS:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            raise AxolotlConfigError(
                "axolotl_not_installed",
                "training_extra_not_installed",
                state=STATE_BLOCKED,
            ) from None
    if versions[AXOLOTL_DISTRIBUTION] not in _PINNED_VERSIONS:
        raise _fail("axolotl_version_mismatch", "installed_axolotl_is_not_the_pinned_release")
    return versions


# Any of these enabled in the validated config is a refusal, whatever produced it.
_MUST_STAY_OFF: Final = (
    ("trust_remote_code", "remote_code_refused"),
    ("hub_model_id", "hub_push_refused"),
    ("hub_strategy", "hub_push_refused"),
    ("push_dataset_to_hub", "hub_push_refused"),
    ("use_wandb", "external_callback_refused"),
    ("wandb_project", "external_callback_refused"),
    ("use_mlflow", "external_callback_refused"),
    ("mlflow_tracking_uri", "external_callback_refused"),
    ("use_comet", "external_callback_refused"),
    ("use_trackio", "external_callback_refused"),
    ("trackio_space_id", "external_callback_refused"),
    ("use_tensorboard", "external_callback_refused"),
    ("use_otel_metrics", "external_callback_refused"),
    ("plugins", "plugin_refused"),
    ("use_ray", "cloud_launch_refused"),
    ("deepspeed", "cloud_launch_refused"),
    ("fsdp_config", "cloud_launch_refused"),
    ("auto_resume_from_checkpoints", "config_value_invalid"),
)


def _same_value(emitted: object, validated: object) -> bool:
    if isinstance(emitted, dict):
        return isinstance(validated, Mapping) and all(
            _same_value(v, validated.get(k)) for k, v in emitted.items()
        )
    if isinstance(emitted, list):
        return (
            isinstance(validated, list | tuple)
            and len(validated) == len(emitted)
            and all(_same_value(a, b) for a, b in zip(emitted, validated, strict=True))
        )
    if type(emitted) is bool:
        return validated is emitted
    if isinstance(emitted, int | float):
        return (
            type(validated) in (int, float)
            and isinstance(validated, int | float)
            and float(validated) == float(emitted)
        )
    return validated == emitted


def _validate_offline(raw: bytes) -> Any:
    try:
        from axolotl.integrations.base import get_builtin_plugins, reset_plugin_entry_points_cache
        from axolotl.utils.config import validate_config
        from axolotl.utils.dict import DictDefault
    except ImportError:
        raise AxolotlConfigError(
            "axolotl_not_installed", "axolotl_import_failed", state=STATE_BLOCKED
        ) from None
    reset_plugin_entry_points_cache()
    check_installed_plugins(get_builtin_plugins())
    try:
        return validate_config(DictDefault(json.loads(raw)))
    except Exception:  # noqa: BLE001  # pydantic or validator error; never echo the value
        raise _fail("axolotl_config_rejected", "installed_axolotl_schema_refused_config") from None


def validate_with_installed_axolotl(config_path: Path, expected_sha256: str) -> dict[str, Any]:
    """Re-reads the written config, checks its hash, and validates it with the installed Axolotl
    release's own schema (`axolotl.utils.config.validate_config`). Returns the validated config."""
    try:
        raw = config_path.read_bytes()
    except OSError:
        raise _fail("config_file_tampered", "config_file_unreadable") from None
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise _fail("config_file_tampered", "config_file_differs_from_compiled_hash")
    emitted = json.loads(raw)
    installed_dependency_tuple()
    saved = {name: os.environ.get(name) for name in OFFLINE_ENVIRONMENT}
    os.environ.update(OFFLINE_ENVIRONMENT)
    try:
        validated = _validate_offline(raw)
    finally:
        for name, before in saved.items():
            if before is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = before
    result = validated.to_dict() if hasattr(validated, "to_dict") else dict(validated)
    if _names_lm_eval(result.get("plugins")) or any(
        result[key] for key in sorted(result) if type(key) is str and _matches(key, _LM_EVAL_KEYS)
    ):
        raise _fail("lm_eval_integration_refused", "validated_config_enables_lm_eval")
    for key, code in _MUST_STAY_OFF:
        if result.get(key):
            raise _fail(code, "validated_config_enables_a_refused_feature")
    for key, value in emitted.items():
        if not _same_value(value, result.get(key)):
            raise _fail("axolotl_config_drifted", "installed_axolotl_changed_an_emitted_value")
    return result


# -- the entry point -----------------------------------------------------------------------------


def compile_axolotl_inputs(
    config: ResolvedTrainingConfig,
    *,
    job_directory: Path,
    base_directory: Path,
    renderer: ChatRenderer,
    splits: Sequence[DatasetSplit],
    resume_from: Path | None = None,
    organization_id: str | None = None,
    project_id: str | None = None,
    launch_gate: Mapping[str, Any] | None = None,
    base_facts: Mapping[str, Any] | None = None,
    tokenizer_revision: str | None = None,
) -> CompiledAxolotlInputs:
    """Compiles one prepared job (FTF-0706 `PreparedTrainingJob`: its `job_directory`,
    `base.directory` and `chat_renderer`) into Axolotl's local config and dataset files under
    `<job>/axolotl/`. Raises `AxolotlConfigError` (the directory removed) on any refusal.
    `organization_id` / `project_id`, when the caller knows them, are recorded in the manifest
    (`compiled.json`) so that whoever runs the job can refuse a run claimed for another tenant.
    `launch_gate` (FTF-R003-P4-F1, `qlora_eligibility.gate_inputs_of` of the prepared base) is
    recorded there too, under the manifest digest, for the run to re-judge on the leased device.
    `base_facts` (FTF-0715-P3, `final_adapter_packaging.base_facts` of the verified base) is
    recorded the same way, for the package to be built from; its `base_manifest_sha256` must be
    the manifest of `base_directory` (`base_facts_not_this_base`). With `tokenizer_revision`
    (FTF-H014-P2, the resolved configuration's pinned revision) the template and quantization
    fingerprint of the compiled config and the base is recorded there too
    (`template_quantization_fingerprint`), for the run and every resume to recompute; when
    base facts are recorded the revision must be theirs (`base_facts_not_this_base`)."""
    for value in (organization_id, project_id):
        if value is not None and not _canonical_uuid(value):
            raise _fail("config_value_invalid", "owner_id_is_not_a_canonical_uuid")
    if not verify_config_sha256(config):
        raise _fail("training_config_integrity_failed", "config_hash_does_not_match_document")
    if job_directory.name not in {config.config_sha256} or not job_directory.is_dir():
        raise _fail("job_config_mismatch", "job_directory_is_not_this_config")
    if config.method not in ("lora", "qlora"):
        raise _fail("method_not_supported", "only_lora_and_qlora_compile_to_axolotl")
    server = config.doc["server"]
    train, validation = _ordered_splits(splits, server)
    max_seq_length = int(config.doc["hyperparameters"]["max_seq_length"])

    directory = job_directory / COMPILE_DIRECTORY
    try:
        directory.mkdir(mode=0o700, exist_ok=False)
    except OSError:
        raise _fail("compile_directory_exists", "compile_directory_not_creatable") from None
    try:
        files = (
            _write_split(renderer, train, directory / "train.jsonl", max_seq_length=max_seq_length),
            _write_split(
                renderer, validation, directory / "validation.jsonl", max_seq_length=max_seq_length
            ),
        )
        for file in files:
            if file.rows != server[f"{file.role}_count"]:
                raise _fail("dataset_count_mismatch", "rows_differ_from_frozen_manifest_count")
        document = _axolotl_config(
            config.doc,
            job_directory=job_directory,
            base_directory=base_directory,
            train_path=files[0].path,
            validation_path=files[1].path,
            resume_from=resume_from,
        )
        check_axolotl_config(document, job_directory)
        raw = (_canonical(document) + "\n").encode("ascii")
        config_path = directory / CONFIG_NAME
        fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        config_sha256 = hashlib.sha256(raw).hexdigest()
        validate_with_installed_axolotl(config_path, config_sha256)
        dependencies = installed_dependency_tuple()
        effective = {k: document[k] for k in _EFFECTIVE_KEYS}
        compiled_base = _compiled_base_manifest(base_directory)
        if base_facts is not None and base_facts.get("base_manifest_sha256") != compiled_base:
            raise _fail("base_facts_not_this_base", "base_facts_record_another_base_manifest")
        fingerprint = None
        if tokenizer_revision is not None:
            if (
                base_facts is not None
                and base_facts.get("tokenizer_revision") != tokenizer_revision
            ):
                raise _fail("base_facts_not_this_base", "base_facts_record_another_tokenizer")
            try:
                fingerprint = {
                    "sha256": template_quantization_fingerprint(
                        document, base_directory, tokenizer_revision
                    ),
                    "tokenizer_revision": tokenizer_revision,
                }
            except FingerprintUnavailable as refused:
                raise _fail(refused.code, refused.reason) from None
        _write_manifest(
            directory,
            training_config_sha256=config.config_sha256,
            config_sha256=config_sha256,
            datasets=files,
            effective=effective,
            dependencies=dependencies,
            max_wall_clock_seconds=float(config.doc["budget"]["max_wall_clock_seconds"]),
            organization_id=organization_id,
            project_id=project_id,
            launch_gate=launch_gate,
            base_manifest_sha256=compiled_base,
            base_facts=base_facts,
            template_quantization_fingerprint=fingerprint,
        )
    except BaseException:
        for leftover in sorted(directory.glob("*")):
            leftover.unlink(missing_ok=True)
        directory.rmdir()
        raise
    return CompiledAxolotlInputs(
        directory=directory,
        config_path=config_path,
        config=MappingProxyType(document),
        config_sha256=config_sha256,
        training_config_sha256=config.config_sha256,
        datasets=files,
        effective_hyperparameters=MappingProxyType(effective),
        dependency_tuple=MappingProxyType(dependencies),
    )


def _manifest_document(
    *,
    training_config_sha256: str,
    config_sha256: str,
    datasets: Sequence[AxolotlDatasetFile],
    effective: Mapping[str, Any],
    dependencies: Mapping[str, str],
    max_wall_clock_seconds: float,
    organization_id: str | None,
    project_id: str | None,
    launch_gate: Mapping[str, Any] | None = None,
    base_manifest_sha256: str | None = None,
    base_facts: Mapping[str, Any] | None = None,
    template_quantization_fingerprint: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    gate: dict[str, Any] = {} if launch_gate is None else {"launch_gate": dict(launch_gate)}
    if template_quantization_fingerprint is not None:
        gate["template_quantization_fingerprint"] = dict(template_quantization_fingerprint)
    if base_manifest_sha256 is not None:
        gate["base_manifest_sha256"] = base_manifest_sha256
    if base_facts is not None:
        gate["base_facts"] = dict(base_facts)
    owner = {
        key: value
        for key, value in (("organization_id", organization_id), ("project_id", project_id))
        if value is not None
    }
    return {
        **owner,
        **gate,
        "format": INPUTS_FORMAT,
        "max_wall_clock_seconds": max_wall_clock_seconds,
        "training_config_sha256": training_config_sha256,
        "config": {"file": CONFIG_NAME, "sha256": config_sha256},
        "datasets": [
            {
                "role": f.role,
                "role_sha256": f.role_sha256,
                "file": f.path.name,
                "sha256": f.sha256,
                "rows": f.rows,
                "tokens": f.tokens,
                "supervised_tokens": f.supervised_tokens,
            }
            for f in datasets
        ],
        "effective_hyperparameters": dict(effective),
        "dependency_tuple": dict(dependencies),
    }


def _compiled_base_manifest(base_directory: Path) -> str:
    """FTF-R003-P4-F1: the manifest of the base the job is compiled against (FTF-0708-P1's own
    `base_manifest_sha256`), recorded under the inputs digest for the launch to require."""
    from workers.training.adapters.axolotl_adapter.supervisor import (
        AxolotlRunError,
        base_manifest_sha256,
    )

    try:
        return base_manifest_sha256(base_directory)
    except AxolotlRunError:
        raise _fail("base_modified", "base_is_not_plain_verified_files") from None


def _write_manifest(directory: Path, **values: Any) -> None:
    raw = (_canonical(_manifest_document(**values)) + "\n").encode("ascii")
    fd = os.open(directory / INPUTS_MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)


def _fingerprint_shape(value: object) -> bool:
    """A recorded fingerprint: exactly a sha256 and a non-empty tokenizer revision."""
    return (
        type(value) is dict
        and set(value) == {"sha256", "tokenizer_revision"}
        and type(value["sha256"]) is str
        and _SHA256_HEX.fullmatch(value["sha256"]) is not None
        and type(value["tokenizer_revision"]) is str
        and bool(value["tokenizer_revision"])
    )


def _canonical_uuid(value: object) -> bool:
    try:
        return type(value) is str and str(uuid.UUID(value)) == value
    except ValueError:
        return False


@dataclass(frozen=True)
class CompiledJob:
    """A compiled job read back by `load_compiled_inputs`: its inputs, its wall-clock budget and,
    when the compile recorded them, the organization and project it was compiled for."""

    inputs: CompiledAxolotlInputs
    max_wall_clock_seconds: float
    organization_id: str | None
    project_id: str | None
    # FTF-R003-P4-F1: the launch gate's recorded inputs (None when the compile recorded none)
    # and the manifest of the base the job was compiled against (None: an older manifest).
    launch_gate: Mapping[str, Any] | None = None
    base_manifest_sha256: str | None = None
    # FTF-0715-P3: the base facts `prepare` recorded (`ftf.base_facts.v1`; None: none recorded),
    # under the same digest, read by the package and checked there.
    base_facts: Mapping[str, Any] | None = None
    # FTF-H014-P2: the template and quantization fingerprint `prepare` recorded, with the tokenizer
    # revision it was computed with (`{"sha256", "tokenizer_revision"}`; None: none recorded).
    template_quantization_fingerprint: Mapping[str, str] | None = None


def inputs_sha256(compiled: CompiledAxolotlInputs) -> str:
    """The digest of the compile's manifest (`<job>/axolotl/compiled.json`): what the compile's
    caller records and hands to whoever runs the job (`load_compiled_inputs`)."""
    return hashlib.sha256((compiled.directory / INPUTS_MANIFEST).read_bytes()).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_compiled_inputs(job_directory: Path, expected_sha256: str) -> CompiledJob:
    """The compiled job in `<job>/axolotl/`, its wall-clock budget (the resolved config's
    `budget.max_wall_clock_seconds`, recorded at compile time) and the owner ids the compile
    recorded, rebuilt only when its manifest's
    digest is `expected_sha256` (the digest the caller recorded when it was compiled) and every
    file the manifest names still has its sha256. A missing directory, manifest or file is
    `inputs_missing`; a digest that differs, a file changed, or any file the compile never wrote
    (only its own config, datasets, manifest and the supervisor's `resume-<step>.yml` belong
    there) is `inputs_tampered`. Nothing in the manifest is read before its digest matches."""
    directory = job_directory / COMPILE_DIRECTORY
    manifest_path = directory / INPUTS_MANIFEST
    if (
        not job_directory.is_absolute()
        or directory.is_symlink()
        or not directory.is_dir()
        or manifest_path.is_symlink()
        or not manifest_path.is_file()
    ):
        raise _blocked("inputs_missing", "compiled_inputs_not_found")
    raw = manifest_path.read_bytes()
    if not same_digest(expected_sha256, hashlib.sha256(raw).hexdigest()):
        raise _blocked("inputs_tampered", "manifest_differs_from_recorded_digest")
    try:
        manifest = json.loads(raw)
        config_entry = manifest["config"]
        entries = manifest["datasets"]
        training_sha = manifest["training_config_sha256"]
        seconds = manifest["max_wall_clock_seconds"]
        owner = {key: manifest.get(key) for key in ("organization_id", "project_id")}
        gate = manifest.get("launch_gate")
        base = manifest.get("base_manifest_sha256")
        facts = manifest.get("base_facts")
        fingerprint = manifest.get("template_quantization_fingerprint")
        if (fingerprint is not None and not _fingerprint_shape(fingerprint)) or (
            (gate is not None and type(gate) is not dict)
            or (facts is not None and type(facts) is not dict)
            or (base is not None and (type(base) is not str or not _SHA256_HEX.fullmatch(base)))
            or any(v is not None and not _canonical_uuid(v) for v in owner.values())
            or type(seconds) is not float
            or not math.isfinite(seconds)
            or seconds <= 0
            or type(manifest["format"]) is not int
            or manifest["format"] != INPUTS_FORMAT
            or config_entry["file"] != CONFIG_NAME
            or [e["file"] for e in entries] != ["train.jsonl", "validation.jsonl"]
        ):
            raise ValueError("manifest_shape")
    except (ValueError, KeyError, TypeError):
        raise _blocked("inputs_tampered", "manifest_unreadable") from None
    if job_directory.name != training_sha:
        raise _blocked("inputs_tampered", "job_directory_is_not_this_config")
    named = {INPUTS_MANIFEST, CONFIG_NAME, *(e["file"] for e in entries)}
    for child in directory.iterdir():
        if child.name not in named and not (
            _RESUME_CONFIG.fullmatch(child.name) and child.is_file() and not child.is_symlink()
        ):
            raise _blocked("inputs_tampered", "file_the_compile_never_wrote")
    for name, digest in [
        (CONFIG_NAME, config_entry["sha256"]),
        *((e["file"], e["sha256"]) for e in entries),
    ]:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise _blocked("inputs_missing", "compiled_file_missing")
        if not same_digest(digest, _file_sha256(path)):
            raise _blocked("inputs_tampered", "compiled_file_changed")
    config_path = directory / CONFIG_NAME
    document = json.loads(config_path.read_bytes())
    compiled = CompiledAxolotlInputs(
        directory=directory,
        config_path=config_path,
        config=MappingProxyType(document),
        config_sha256=config_entry["sha256"],
        training_config_sha256=training_sha,
        datasets=tuple(
            AxolotlDatasetFile(
                role=e["role"],
                role_sha256=e["role_sha256"],
                path=directory / e["file"],
                sha256=e["sha256"],
                rows=e["rows"],
                tokens=e["tokens"],
                supervised_tokens=e["supervised_tokens"],
            )
            for e in entries
        ),
        effective_hyperparameters=MappingProxyType(manifest["effective_hyperparameters"]),
        dependency_tuple=MappingProxyType(manifest["dependency_tuple"]),
    )
    return CompiledJob(
        inputs=compiled,
        max_wall_clock_seconds=seconds,
        organization_id=owner["organization_id"],
        project_id=owner["project_id"],
        launch_gate=gate,
        base_manifest_sha256=base,
        base_facts=facts,
        template_quantization_fingerprint=fingerprint,
    )


def compile_resume_config(
    compiled: CompiledAxolotlInputs, *, job_directory: Path, checkpoint: Path
) -> CompiledAxolotlInputs:
    """The same compiled job, resumed from one of its own checkpoints: the identical config plus
    `resume_from_checkpoint`, written as `<job>/axolotl/resume-<step>.yml`, guard-checked and
    validated by the installed release. The datasets and every other value are unchanged (Section
    17: exact resume under the same locked configuration). Whether the checkpoint may be trusted
    is the supervisor's check (`trusted_resume_checkpoint`), made again before the launch."""
    document = dict(compiled.config)
    if "resume_from_checkpoint" in document:
        raise _fail("config_value_invalid", "already_a_resume_config")
    document["resume_from_checkpoint"] = str(checkpoint)
    check_axolotl_config(document, job_directory)
    raw = (_canonical(document) + "\n").encode("ascii")
    step = checkpoint.name.removeprefix("checkpoint-")
    path = job_directory / COMPILE_DIRECTORY / f"resume-{step}.yml"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        raise _fail("compile_directory_exists", "resume_config_already_written") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        validate_with_installed_axolotl(path, digest)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return dataclasses.replace(
        compiled, config_path=path, config=MappingProxyType(document), config_sha256=digest
    )
