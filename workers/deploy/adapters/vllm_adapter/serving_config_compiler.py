"""vLLM serving configuration compiler (FTF-1003-P1; FINE_TUNING_FACTORY_RELEASE_1.md Sections
34-36, 68.1, 77.3 and 78.5).

Refined from the packet path `services/serving-controller/vllm/vllm_serving_controller.py` to
`workers/deploy/adapters/vllm_adapter/` (`services/` is not an importable package; this mirrors the
Axolotl and Inspect AI adapters). vLLM is the reused serving engine
(docs/architecture/REFERENCE_REPOSITORIES.md): the Factory owns this adapter, policy and evidence
layer around it and never the engine itself. The engine is pinned to one exact release in its own uv
project and lock (workers/deploy/vllm_engine); this module never imports vLLM.

`compile_serving_inputs` turns ONE approved serving configuration into the vLLM process inputs, in a
fixed order, and refuses everything else with a typed `VllmServingConfigError` (static reason, never
the offending value):

  1. default-deny keys: only the enumerated configuration keys. A key that names engine flags,
     remote code, a remote model or download, a telemetry sink, runtime adapter management or an
     inline secret is refused with its own code (`serving_flag_not_allowed`, `remote_code_refused`,
     `remote_model_refused`, `telemetry_refused`, `adapter_not_approved`, `secret_inline_refused`);
  2. scope: the configuration's organization, project and model version must be the verified
     artifact's; any other answer is `artifact_not_found`, identical to a missing artifact;
  3. network and authentication: the bind address and port must be the ones the deployment declares
     (`bind_address_refused`, `port_not_declared`), and the deployment must name the secret that
     holds the endpoint key (`authentication_required`). The key itself is never in the argv: the
     launcher injects it as `VLLM_API_KEY` from that secret reference;
  4. bounded values (`serving_value_invalid`);
  5. the artifact: under a declared approved root, resolved by FTF-0304's `resolve_local_artifact`
     (no symlink, no escape, no executable, stable bytes) and its recomputed digest equal to the
     registry digest (`artifact_digest_mismatch`); custom modelling code (`*.py`, `auto_map`) is
     `remote_code_refused` and pickle weight formats are `unsafe_weight_format`;
  6. adapters: only approved adapters of the same scope, each digest re-verified, whose recorded
     base is exactly this artifact's digest and whose rank fits the declared maximum
     (`adapter_not_approved`); they are loaded at startup, never at runtime;
  7. the argv, written in a fixed order, re-checked by the default-deny `check_vllm_arguments`
     (which the launcher re-runs before any start), and a canonical configuration hash
     (`serving_config_sha256`, the ModelVersion column FTF-1001 reserved for this task).

`validate_with_pinned_vllm` then runs the pinned release's own serve parser on the compiled argv in
the engine environment (engine_parser_probe.py) and fails closed: `vllm_engine_not_installed`
(state `blocked`), `vllm_version_mismatch`, `vllm_config_rejected` or `vllm_config_drifted` (the
parser or the engine argument mapping changed an emitted value, or a must-stay-off switch is on).
The probe selects vLLM's CPU platform only so the parser can compute its defaults on a host without
a GPU; it starts no engine. Real-GPU serving is FTF-1003-P2 and owed on real hardware
(CLAUDE.md "GPU evidence until release").

`verify_engine_lock` checks the engine lock (exact vLLM pin, patched setuptools) and builds the
vLLM `componentVersionLock` entry of spec/component-lock.schema.json.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import math
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from packages.litellm_client.secret_manager_integration import (
    SecretRefFormatError,
    parse_secret_ref,
)

from app.artifacts.local_artifact_resolver import resolve_local_artifact
from app.model_versions.tool_call_parser import TOOL_CALL_PARSERS, infer_tool_call_parser

__all__ = [
    "API_KEY_ENVIRONMENT_VARIABLE",
    "COMPONENT_KEY",
    "ENGINE_ENVIRONMENT",
    "ENGINE_LOCK_PATH",
    "ENGINE_PYTHON",
    "VLLM_PINNED_VERSION",
    "VLLM_SERVING_ERROR_CODES",
    "ApprovedAdapterRef",
    "CompiledServingInputs",
    "PinnedParserResult",
    "QUALIFIED_VLLM_WHEELS",
    "ServingDeclaration",
    "VerifiedArtifactRef",
    "VllmServingConfigError",
    "build_vllm_lock_entry",
    "check_vllm_arguments",
    "compile_serving_inputs",
    "derive_tool_call_parser",
    "validate_with_pinned_vllm",
    "verify_engine_lock",
]

COMPONENT_KEY: Final = "vllm"
VLLM_PINNED_VERSION: Final = "0.34.0"
_PINNED: Final = frozenset({VLLM_PINNED_VERSION})
# locked wheel sha256 -> (release, sha256 of the wheel RECORD's sorted `vllm/` `path,hash` rows):
# the only installed engine content the adapter accepts (control-plane condition, 2026-12-02).
QUALIFIED_VLLM_WHEELS: Final = MappingProxyType(
    {
        "79ca4b3cd74aec08c4bf476bdf0cb15735b605ae5368526a2faae1e30f044ca2": (
            "0.34.0",
            "49243bb0341523299fb395c3677eb481d019fdd8db17d8ba6a1bc4d08088837b",
        )
    }
)
MIN_SETUPTOOLS: Final = (84, 1, 0)
ENGINE_PROJECT: Final = Path(__file__).resolve().parents[2] / "vllm_engine"
ENGINE_LOCK_PATH: Final = ENGINE_PROJECT / "uv.lock"
ENGINE_PYTHON: Final = ENGINE_PROJECT / ".venv" / "bin" / "python"
PROBE_SCRIPT: Final = Path(__file__).resolve().with_name("engine_parser_probe.py")
API_KEY_ENVIRONMENT_VARIABLE: Final = "VLLM_API_KEY"
STATE_FAILED: Final = "failed"
STATE_BLOCKED: Final = "blocked"

# The engine process environment, complete (the launcher starts from an EMPTY environment, adds
# these and the API key from its secret reference, nothing else). Usage statistics and tracking are
# vLLM's documented outbound switches (Section 78.5); the hub is offline; runtime LoRA updating and
# the development endpoints are off.
ENGINE_ENVIRONMENT: Final = MappingProxyType(
    {
        "DO_NOT_TRACK": "1",
        "HF_DATASETS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "VLLM_ALLOW_RUNTIME_LORA_UPDATING": "0",
        "VLLM_DO_NOT_TRACK": "1",
        "VLLM_NO_USAGE_STATS": "1",
        # FTF-1003-P2: no vLLM plugin is loaded. The pinned release ships two general plugins,
        # `lora_filesystem_resolver` and `lora_hf_hub_resolver` (the latter fetches adapters from
        # the Hugging Face hub on request); an empty allow-list loads none of them.
        "VLLM_PLUGINS": "",
        "VLLM_SERVER_DEV_MODE": "0",
    }
)
_EXPECTED_SWITCHES: Final = MappingProxyType(
    {
        "VLLM_ALLOW_RUNTIME_LORA_UPDATING": False,
        "VLLM_DO_NOT_TRACK": True,
        "VLLM_NO_USAGE_STATS": True,
        "VLLM_SERVER_DEV_MODE": False,
        "general_plugins_loaded": 0,
    }
)

VLLM_SERVING_ERROR_CODES: Final = (
    "adapter_not_approved",
    "artifact_digest_mismatch",
    "artifact_not_found",
    "authentication_required",
    "bind_address_refused",
    "component_lock_mismatch",
    "path_not_approved",
    "port_not_declared",
    "remote_code_refused",
    "remote_model_refused",
    "secret_inline_refused",
    "serving_flag_not_allowed",
    "serving_value_invalid",
    "telemetry_refused",
    "tool_parser_mismatch",
    # FTF-1006-P2b-A3: a tool-capable deployment whose output cap cannot hold the tool-call round
    # trip its readiness probe makes
    "tool_call_output_cap_too_small",
    "unsafe_weight_format",
    "vllm_config_drifted",
    "vllm_config_rejected",
    "vllm_engine_not_installed",
    "vllm_version_mismatch",
)


class VllmServingConfigError(Exception):
    """A typed refusal. `reason` is static text; no configuration value ever appears in it."""

    def __init__(self, code: str, reason: str, *, state: str = STATE_FAILED) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.state = state


def _fail(code: str, reason: str) -> VllmServingConfigError:
    return VllmServingConfigError(code, reason)


# -- inputs --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ServingDeclaration:
    """What the deployment declares: the only bind address and ports, the secret holding the
    endpoint key, and the roots serving may read verified artifacts from."""

    bind_host: str
    ports: tuple[int, ...]
    api_key_secret_ref: str
    approved_roots: tuple[Path, ...]


@dataclass(frozen=True)
class VerifiedArtifactRef:
    """A registry artifact: its scope, where it lies under an approved root, and the registry's
    recorded `weights_digest` (`sha256:<hex>` of the FTF-0304 local manifest)."""

    organization_id: str
    project_id: str
    model_version_id: str
    approved_root: Path
    source_uri: str
    registry_weights_digest: str
    # FTF-1006-P2: the engine tool-call parser RECORDED on the approved model version by import
    # validation (None: the version is served without tool calls). Never a caller's value.
    tool_call_parser: str | None = None


@dataclass(frozen=True)
class ApprovedAdapterRef:
    """An approved LoRA adapter version and the exact base digest it was trained on."""

    name: str
    organization_id: str
    project_id: str
    model_version_id: str
    approved_root: Path
    source_uri: str
    registry_weights_digest: str
    base_weights_digest: str


@dataclass(frozen=True)
class CompiledServingInputs:
    argv: tuple[str, ...]
    environment: Mapping[str, str]
    api_key_secret_ref: str
    model_path: Path
    weights_digest: str
    adapter_digests: Mapping[str, str]
    expected_namespace: Mapping[str, Any]
    expected_engine: Mapping[str, Any]
    serving_config_sha256: str
    # Section 36 bounds the engine cannot enforce itself, held by the controller's bounded front
    front_limits: Mapping[str, int]
    # FTF-1006-P2: the engine tool-call parser compiled in, or None (tool calls not served)
    tool_call_parser: str | None = None


@dataclass(frozen=True)
class PinnedParserResult:
    record_sha256: str
    vllm_version: str
    setuptools_version: str
    namespace: Mapping[str, Any]
    engine: Mapping[str, Any]
    switches: Mapping[str, bool]
    # FTF-1006-P2: the tool-call parser names the pinned release itself registers
    tool_parsers: tuple[str, ...] = ()


# -- the configuration allow-list ----------------------------------------------------------------

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SECRET_REF_MAX: Final = 256
_DOT_SEGMENT: Final = re.compile(r"(?:^|/)\.{0,2}(?:/|$)")  # an empty, `.` or `..` path segment


def _is_secret_reference(reference: object) -> bool:
    """An `openbao://<mount>/<path>/<field>` reference (FTF-0202's own parser), bounded, with no
    empty, `.` or `..` path segment. The endpoint key itself never enters the compiled inputs."""
    if type(reference) is str and _K8S_SECRET_REF.fullmatch(reference):
        return True
    try:
        parsed = parse_secret_ref(reference)
    except SecretRefFormatError:
        return False
    return len(str(reference)) <= _SECRET_REF_MAX and _DOT_SEGMENT.search(parsed.path) is None


_SAFE_PATH = re.compile(r"/[A-Za-z0-9._/-]{1,4095}")
_SOURCE_URI = re.compile(r"[A-Za-z0-9._-][A-Za-z0-9._/-]{0,1023}")
# FTF-1003-P4: the endpoint key of a BYOC deployment is a Kubernetes Secret in the deployment's
# own namespace, injected by `secretKeyRef`: `kubernetes-secret://<secret name>/<key>`.
_K8S_SECRET_REF = re.compile(
    r"kubernetes-secret://[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?/[-._a-zA-Z0-9]{1,253}"
)
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_LORA_RANKS: Final = frozenset({8, 16, 32, 64, 128, 256})
_UNSAFE_WEIGHT_SUFFIXES: Final = (".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt")

# Section 36 bounds held by the controller's front, never passed to the engine.
FRONT_LIMIT_KEYS: Final = ("max_request_bytes", "max_output_tokens", "max_response_s")
_IDENTITY_KEYS: Final = ("organization_id", "project_id", "deployment_id", "model_version_id")
_REQUIRED_KEYS: Final = frozenset(
    {
        *_IDENTITY_KEYS,
        "served_model_name",
        "host",
        "port",
        "max_model_len",
        "max_num_seqs",
        "max_num_queued_reqs",
        "gpu_memory_utilization",
        "dtype",
        "tensor_parallel_size",
        "seed",
        *FRONT_LIMIT_KEYS,
    }
)
_OPTIONAL_KEYS: Final = frozenset(
    {
        "max_num_batched_tokens",
        "max_num_queued_tokens",
        "enforce_eager",
        "adapters",
        "max_lora_rank",
    }
)
ALLOWED_KEYS: Final = _REQUIRED_KEYS | _OPTIONAL_KEYS


def _is_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _is_utilization(value: object) -> bool:
    return type(value) is float and math.isfinite(value) and 0.1 <= value <= 0.95


_VALUE_CHECKS: Final = MappingProxyType(
    {
        "organization_id": lambda v: type(v) is str and _ID.fullmatch(v) is not None,
        "project_id": lambda v: type(v) is str and _ID.fullmatch(v) is not None,
        "deployment_id": lambda v: type(v) is str and _ID.fullmatch(v) is not None,
        "model_version_id": lambda v: type(v) is str and _ID.fullmatch(v) is not None,
        "served_model_name": lambda v: type(v) is str and _NAME.fullmatch(v) is not None,
        "max_model_len": lambda v: _is_int(v, 16, 131072),
        "max_num_seqs": lambda v: _is_int(v, 1, 256),
        # Section 36 waiting-queue bound: the pinned engine answers 503 past it
        "max_num_queued_reqs": lambda v: _is_int(v, 1, 4096),
        "max_num_queued_tokens": lambda v: _is_int(v, 16, 1048576),
        "max_request_bytes": lambda v: _is_int(v, 1024, 16 << 20),
        "max_output_tokens": lambda v: _is_int(v, 1, 131072),
        "max_response_s": lambda v: _is_int(v, 1, 3600),
        "max_num_batched_tokens": lambda v: _is_int(v, 16, 262144),
        "gpu_memory_utilization": _is_utilization,
        "dtype": lambda v: v in ("auto", "bfloat16", "float16"),
        "tensor_parallel_size": lambda v: type(v) is int and v in (1, 2, 4, 8),
        "seed": lambda v: _is_int(v, 0, 2**31 - 1),
        "enforce_eager": lambda v: type(v) is bool,
        "max_lora_rank": lambda v: type(v) is int and v in _LORA_RANKS,
    }
)

# Keys refused with their own code (normalized: lower case, leading dashes dropped, `-` -> `_`).
_FAMILY_CODES: Final = (
    ("remote_code_refused", frozenset({"trust_remote_code", "code_revision"})),
    (
        "remote_model_refused",
        frozenset(
            {
                "model",
                "model_tag",
                "model_uri",
                "tokenizer",
                "revision",
                "tokenizer_revision",
                "download_dir",
                "hf_token",
                "hf_overrides",
            }
        ),
    ),
    (
        "telemetry_refused",
        frozenset(
            {
                "otlp_traces_endpoint",
                "collect_detailed_traces",
                "enable_log_requests",
                "enable_log_outputs",
                "vllm_no_usage_stats",
                "vllm_usage_stats_server",
                "do_not_track",
            }
        ),
    ),
    (
        "adapter_not_approved",
        frozenset(
            {
                "enable_lora",
                "lora_modules",
                "max_loras",
                "max_cpu_loras",
                "vllm_allow_runtime_lora_updating",
            }
        ),
    ),
    ("secret_inline_refused", frozenset({"api_key", "vllm_api_key", "hf_token_value"})),
)


def _refuse_unlisted(key: str) -> VllmServingConfigError:
    normalized = key.lower().lstrip("-").replace("-", "_")
    for code, names in _FAMILY_CODES:
        if normalized in names:
            return _fail(code, "configuration_key_refused")
    return _fail("serving_flag_not_allowed", "configuration_key_not_on_allow_list")


def _check_request(request: object) -> dict[str, Any]:
    if type(request) is not dict or any(type(k) is not str for k in request):
        raise _fail("serving_value_invalid", "configuration_is_not_a_string_keyed_mapping")
    for key in sorted(request):
        if key not in ALLOWED_KEYS:
            raise _refuse_unlisted(key)
    if _REQUIRED_KEYS - request.keys():
        raise _fail("serving_value_invalid", "required_key_missing")
    return request


def _check_declaration(declaration: ServingDeclaration, request: Mapping[str, Any]) -> None:
    if not _is_secret_reference(declaration.api_key_secret_ref):
        raise _fail("authentication_required", "endpoint_key_secret_reference_missing")
    try:
        declared_host = ipaddress.ip_address(declaration.bind_host)
    except ValueError:
        raise _fail("bind_address_refused", "declared_bind_address_not_an_ip_literal") from None
    if declaration.bind_host != str(declared_host):
        raise _fail("bind_address_refused", "declared_bind_address_not_canonical")
    if request["host"] != str(declared_host):
        raise _fail("bind_address_refused", "bind_address_not_declared")
    port = request["port"]
    if type(port) is not int or port not in declaration.ports or not 1024 <= port <= 65535:
        raise _fail("port_not_declared", "port_not_declared")


def _check_values(request: Mapping[str, Any]) -> None:
    for key in sorted(_VALUE_CHECKS.keys() & request.keys()):
        if not _VALUE_CHECKS[key](request[key]):
            raise _fail("serving_value_invalid", "value_outside_enumerated_range")
    adapters = request.get("adapters", [])
    if type(adapters) is not list or len(adapters) > 8:
        raise _fail("serving_value_invalid", "adapters_must_be_a_bounded_list")
    for name in adapters:
        if type(name) is not str or _NAME.fullmatch(name) is None:
            raise _fail("serving_value_invalid", "adapter_name_invalid")
    if len(set(adapters)) != len(adapters) or request["served_model_name"] in adapters:
        raise _fail("serving_value_invalid", "adapter_names_not_unique")
    if ("max_lora_rank" in request) != bool(adapters):
        raise _fail("serving_value_invalid", "max_lora_rank_iff_adapters")
    if request["max_num_queued_reqs"] < request["max_num_seqs"]:
        # in-flight cap below concurrency would refuse work the engine could run
        raise _fail("serving_value_invalid", "queue_bound_below_concurrency")
    if request["max_output_tokens"] >= request["max_model_len"]:
        # the output cap must leave room for a prompt inside the context
        raise _fail("serving_value_invalid", "output_cap_not_below_context")


# -- artifacts -----------------------------------------------------------------------------------


def _in_scope(ref: VerifiedArtifactRef | ApprovedAdapterRef, request: Mapping[str, Any]) -> bool:
    return (ref.organization_id, ref.project_id) == (
        request["organization_id"],
        request["project_id"],
    )


def _verified_directory(
    ref: VerifiedArtifactRef | ApprovedAdapterRef, declaration: ServingDeclaration
) -> Path:
    """Re-resolves the artifact under its approved root and re-computes its digest."""
    try:
        root = ref.approved_root.resolve(strict=True)
        roots = {r.resolve(strict=True) for r in declaration.approved_roots}
    except OSError:
        raise _fail("path_not_approved", "approved_root_unavailable") from None
    if root not in roots:
        raise _fail("path_not_approved", "root_not_declared_for_serving")
    try:
        manifest = resolve_local_artifact(root, ref.source_uri)
    except (ValueError, OSError):
        raise _fail("path_not_approved", "artifact_path_refused") from None
    if not _DIGEST.fullmatch(ref.registry_weights_digest) or not hmac.compare_digest(
        f"sha256:{manifest.manifest_sha256}", ref.registry_weights_digest
    ):
        raise _fail("artifact_digest_mismatch", "recomputed_digest_differs_from_registry")
    directory = root / ref.source_uri
    if not directory.is_dir() or not _SAFE_PATH.fullmatch(str(directory)):
        raise _fail("path_not_approved", "artifact_is_not_a_safe_directory")
    for entry in manifest.entries:
        name = entry.relative_path.lower()
        if name.endswith(".py"):
            raise _fail("remote_code_refused", "artifact_carries_code")
        if name.endswith(_UNSAFE_WEIGHT_SUFFIXES):
            raise _fail("unsafe_weight_format", "artifact_carries_pickle_weights")
    return directory


def _read_json(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _fail("serving_value_invalid", "artifact_metadata_unreadable") from None
    if type(document) is not dict:
        raise _fail("serving_value_invalid", "artifact_metadata_unreadable")
    return document


def _check_model_directory(directory: Path) -> None:
    config = _read_json(directory / "config.json")
    if "auto_map" in config:
        raise _fail("remote_code_refused", "model_config_requests_custom_code")


def _chat_template(directory: Path) -> str | None:
    """The chat template text a verified model directory carries (`chat_template.jinja`,
    `chat_template.json` or `tokenizer_config.json`), or None. Sources that disagree, and a
    template that is not one text, are refused: the engine would pick one silently."""
    found: dict[str, None] = {}
    jinja = directory / "chat_template.jinja"
    if jinja.is_file():
        try:
            found[jinja.read_text(encoding="utf-8")] = None
        except (OSError, ValueError):
            raise _fail("serving_value_invalid", "chat_template_unreadable") from None
    for name in ("chat_template.json", "tokenizer_config.json"):
        if (directory / name).is_file():
            template = _read_json(directory / name).get("chat_template")
            if template is not None and type(template) is not str:
                raise _fail("serving_value_invalid", "chat_template_is_not_one_text")
            if template is not None:
                found[template] = None
    if len(found) > 1:
        raise _fail("serving_value_invalid", "chat_template_sources_disagree")
    return next(iter(found), None)


def derive_tool_call_parser(directory: Path) -> str | None:
    """FTF-1006-P2: the engine tool-call parser the chat template of a VERIFIED model directory
    calls for, by the same pinned inference import validation recorded it with, or None."""
    return infer_tool_call_parser(_chat_template(directory))


def _confirmed_tool_call_parser(recorded: str | None, directory: Path) -> str | None:
    """The parser a deployment is compiled with: the model version's RECORDED parser, and only
    when the verified files still derive the same one. No record means no tool calls, whatever
    the files say (a version imported before the record existed). A record the files do not
    confirm is refused: the files are not the ones the record was made from."""
    if recorded is None:
        return None
    derived = derive_tool_call_parser(directory)
    try:
        # the derived parser, looked up by the record exactly as it is stored
        return {derived: derived}[recorded]
    except KeyError:
        raise _fail(
            "tool_parser_mismatch", "verified_template_does_not_derive_the_recorded_parser"
        ) from None


def _check_adapters(
    request: Mapping[str, Any],
    artifact: VerifiedArtifactRef,
    approved: Sequence[ApprovedAdapterRef],
    declaration: ServingDeclaration,
) -> list[tuple[str, Path, str]]:
    by_name: dict[str, ApprovedAdapterRef] = {}
    for ref in approved:
        if _in_scope(ref, request):
            by_name[ref.name] = ref
    resolved: list[tuple[str, Path, str]] = []
    for name in request.get("adapters", []):
        found = by_name.get(name)
        if (
            found is None
            or not _DIGEST.fullmatch(found.base_weights_digest)
            or not hmac.compare_digest(found.base_weights_digest, artifact.registry_weights_digest)
        ):
            raise _fail("adapter_not_approved", "adapter_not_approved_for_this_base")
        directory = _verified_directory(found, declaration)
        adapter_config = _read_json(directory / "adapter_config.json")
        rank = adapter_config.get("r")
        if type(rank) is not int or not 1 <= rank <= request["max_lora_rank"]:
            raise _fail("adapter_not_approved", "adapter_rank_exceeds_declared_maximum")
        resolved.append((name, directory, found.registry_weights_digest))
    return resolved


# -- argv ----------------------------------------------------------------------------------------

# FTF-1006-P2: the engine tool-call parsers a deployment can be started with are the pinned table's
# (app/model_versions/tool_call_parser.py: the names import validation records). The pinned
# release re-checks the compiled name against its own parser registry in
# `validate_with_pinned_vllm`.

# Options the compiler emits, with the value check the guard re-applies. Flags take no value.
_FLAGS: Final = frozenset(
    {
        "--no-trust-remote-code",
        "--disable-prefix-caching",
        "--disable-log-requests",
        "--disable-fastapi-docs",
        "--disable-tokenizer-info-endpoint",
        "--enable-lora",
        "--enforce-eager",
        "--enable-auto-tool-choice",
    }
)
_REQUIRED_FLAGS: Final = frozenset(
    {
        "--no-trust-remote-code",
        "--disable-prefix-caching",
        "--disable-log-requests",
        "--disable-fastapi-docs",
        "--disable-tokenizer-info-endpoint",
    }
)
_ARG_CHECKS: Final = MappingProxyType(
    {
        "--model": lambda v: _SAFE_PATH.fullmatch(v) is not None,
        "--served-model-name": lambda v: _NAME.fullmatch(v) is not None,
        "--host": lambda v: v != "",
        "--port": lambda v: v.isdigit(),
        "--load-format": lambda v: v == "safetensors",
        "--max-model-len": str.isdigit,
        "--max-num-seqs": str.isdigit,
        "--max-num-batched-tokens": str.isdigit,
        "--max-num-queued-reqs": str.isdigit,
        "--max-num-queued-tokens": str.isdigit,
        "--gpu-memory-utilization": lambda v: re.fullmatch(r"0\.[0-9]+", v) is not None,
        "--dtype": lambda v: v in ("auto", "bfloat16", "float16"),
        "--tensor-parallel-size": lambda v: v in ("1", "2", "4", "8"),
        "--seed": str.isdigit,
        "--max-lora-rank": lambda v: v.isdigit() and int(v) in _LORA_RANKS,
        "--max-loras": str.isdigit,
        "--max-cpu-loras": str.isdigit,
        "--lora-modules": lambda v: (
            v.count("=") == 1 and _NAME.fullmatch(v.split("=")[0]) is not None
        ),
        "--tool-call-parser": lambda v: v in TOOL_CALL_PARSERS,
    }
)
_REQUIRED_OPTIONS: Final = frozenset(
    {
        "--model",
        "--served-model-name",
        "--host",
        "--port",
        "--load-format",
        "--max-model-len",
        "--max-num-seqs",
        "--max-num-queued-reqs",
        "--gpu-memory-utilization",
        "--dtype",
        "--tensor-parallel-size",
        "--seed",
    }
)
# How many values each allowed option takes: 0 = flag, 1 = one value, -1 = one or more (to the
# next option).
_ARG_WIDTH: Final = MappingProxyType(
    {**dict.fromkeys(_FLAGS, 0), **dict.fromkeys(_ARG_CHECKS, 1), "--lora-modules": -1}
)
_ARG_FAMILY: Final = MappingProxyType(
    {
        "--trust-remote-code": "remote_code_refused",
        "--api-key": "secret_inline_refused",
        "--otlp-traces-endpoint": "telemetry_refused",
        "--enable-log-requests": "telemetry_refused",
        "--download-dir": "remote_model_refused",
        "--tokenizer": "remote_model_refused",
        "--revision": "remote_model_refused",
        "--hf-token": "remote_model_refused",
    }
)


def _inside(path: str, roots: Sequence[Path]) -> bool:
    candidate = Path(path)
    return any(candidate == root or root in candidate.parents for root in roots)


def check_vllm_arguments(argv: Sequence[str], declaration: ServingDeclaration) -> None:
    """Default-deny guard over a vLLM serve argv: only the options the compiler emits, each with an
    enumerated or bounded value, the declared bind address and port, every path a safe absolute
    path under a declared approved root, and every must-stay-off switch present."""
    if type(argv) is not tuple or any(type(a) is not str for a in argv):
        raise _fail("serving_value_invalid", "argv_is_not_a_tuple_of_strings")
    seen: dict[str, list[str]] = {}
    occurrences: list[str] = []
    index = 0
    while index < len(argv):
        option, inline, _ = argv[index].partition("=")
        if option in _ARG_FAMILY:
            raise _fail(_ARG_FAMILY[option], "argument_refused")
        width = _ARG_WIDTH.get(option)
        if inline or width is None:
            raise _fail("serving_flag_not_allowed", "argument_not_on_allow_list")
        occurrences.append(option)
        index += 1
        if width == 0:
            seen[option] = []
            continue
        # vLLM's `--lora-modules` takes every adapter in ONE occurrence (nargs="+"); a second
        # occurrence silently replaces the first, so it is refused as a repeat below.
        values = list(argv[index : index + 1])
        if width == -1:
            rest = argv[index:]
            values = list(rest[: next((i for i, v in enumerate(rest) if v.startswith("-")), None)])
        if not values:
            raise _fail("serving_flag_not_allowed", "argument_not_on_allow_list")
        if not all(_ARG_CHECKS[option](value) for value in values):
            raise _fail("serving_value_invalid", "argument_value_invalid")
        seen[option] = values
        index += len(values)
    if _REQUIRED_OPTIONS - seen.keys() or _REQUIRED_FLAGS - seen.keys():
        raise _fail("serving_value_invalid", "required_argument_missing")
    if len(occurrences) != len(set(occurrences)):
        raise _fail("serving_value_invalid", "argument_repeated")
    roots = [r.resolve() for r in declaration.approved_roots]
    paths = seen["--model"] + [v.split("=", 1)[1] for v in seen.get("--lora-modules", [])]
    for path in paths:
        if not _SAFE_PATH.fullmatch(path) or not _inside(path, roots):
            raise _fail("path_not_approved", "argument_path_outside_approved_roots")
    if seen["--host"] != [declaration.bind_host]:
        raise _fail("bind_address_refused", "argument_bind_address_not_declared")
    if int(seen["--port"][0]) not in declaration.ports:
        raise _fail("port_not_declared", "argument_port_not_declared")
    lora = seen.get("--lora-modules", [])
    lora_keys = {"--enable-lora", "--max-lora-rank", "--max-loras", "--max-cpu-loras"}
    if bool(lora) != bool(lora_keys & seen.keys()) or (lora and lora_keys - seen.keys()):
        raise _fail("adapter_not_approved", "adapter_arguments_inconsistent")
    if lora and not seen["--max-loras"] == seen["--max-cpu-loras"] == [str(len(lora))]:
        raise _fail("adapter_not_approved", "adapter_count_mismatch")
    if ("--enable-auto-tool-choice" in seen) != ("--tool-call-parser" in seen):
        # auto tool choice without a parser (or a parser nothing uses): never half configured
        raise _fail("serving_value_invalid", "tool_call_arguments_inconsistent")


# -- compile -------------------------------------------------------------------------------------


def _canonical(document: object) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compile_serving_inputs(
    request: object,
    *,
    declaration: ServingDeclaration,
    artifact: VerifiedArtifactRef,
    adapters: Sequence[ApprovedAdapterRef] = (),
) -> CompiledServingInputs:
    """Compiles one approved serving configuration into vLLM process inputs (see module doc).
    FTF-1006-P2: the approved version's RECORDED tool-call parser (`artifact.tool_call_parser`;
    the request refuses every tool key) is compiled in only when the verified template derives
    the same one."""
    config = _checked_config(request, declaration, artifact)
    model_path = _verified_directory(artifact, declaration)
    _check_model_directory(model_path)
    resolved_adapters = _check_adapters(config, artifact, adapters, declaration)
    parser = _confirmed_tool_call_parser(artifact.tool_call_parser, model_path)
    return _assemble(config, declaration, artifact, model_path, resolved_adapters, parser)


def plan_serving_inputs(
    request: object,
    *,
    declaration: ServingDeclaration,
    artifact: VerifiedArtifactRef,
    adapters: Sequence[ApprovedAdapterRef] = (),
) -> CompiledServingInputs:
    """FTF-1003-P4: for a controller that cannot read the artifact (it sits on a cluster volume):
    every check that needs no file, and the exact identity -- `serving_config_sha256` -- that the
    pod must reproduce with `compile_serving_inputs` after verifying the files itself. A pod
    whose verified compile differs refuses to serve. FTF-1004-P3: the approved adapters are
    planned the same way (scope, base digest, digest and path shape; the files, and with them
    each adapter's rank, are the pod's to verify)."""
    config = _checked_config(request, declaration, artifact)
    if config.get("adapters") and not adapters:
        raise _fail("adapter_not_approved", "adapters_not_planned_for_this_provider")
    if artifact.approved_root not in declaration.approved_roots:
        raise _fail("path_not_approved", "root_not_declared_for_serving")
    if not _DIGEST.fullmatch(artifact.registry_weights_digest):
        raise _fail("artifact_digest_mismatch", "registry_digest_malformed")
    model_path = _planned_directory(artifact)
    planned = [ref for ref in adapters if _in_scope(ref, config)]
    by_name = {ref.name: ref for ref in planned}
    if len(planned) != len(adapters) or list(by_name) != list(config.get("adapters", [])):
        # exactly the requested adapters, each approved for this scope, in the requested order
        raise _fail("adapter_not_approved", "adapter_set_differs_from_approved")
    if len({ref.model_version_id for ref in planned}) != len(planned) or len(
        {str(Path(str(ref.source_uri))) for ref in planned}
    ) != len(planned):
        # one version, or one location, under two route names: one set of weights served twice
        raise _fail("adapter_not_approved", "adapter_served_under_two_names")
    resolved: list[tuple[str, Path, str]] = []
    for ref in planned:
        if ref.approved_root != artifact.approved_root:
            raise _fail("path_not_approved", "adapter_outside_the_weights_mount")
        if not _DIGEST.fullmatch(ref.base_weights_digest) or not hmac.compare_digest(
            ref.base_weights_digest, artifact.registry_weights_digest
        ):
            raise _fail("adapter_not_approved", "adapter_not_approved_for_this_base")
        if not _DIGEST.fullmatch(ref.registry_weights_digest):
            raise _fail("artifact_digest_mismatch", "registry_digest_malformed")
        resolved.append((ref.name, _planned_directory(ref), ref.registry_weights_digest))
    # FTF-1006-P2: the recorded parser is planned as it stands; the pod confirms it against the
    # verified template (`compile_serving_inputs`) or refuses
    return _assemble(config, declaration, artifact, model_path, resolved, artifact.tool_call_parser)


def _planned_directory(ref: VerifiedArtifactRef | ApprovedAdapterRef) -> Path:
    """Where an artifact will lie under its mount, from its recorded location alone (no file is
    read): a plain relative path of safe segments."""
    source = ref.source_uri
    if not (
        type(source) is str
        and _SOURCE_URI.fullmatch(source)
        and not {"", ".", ".."} & set(source.split("/"))
    ):
        raise _fail("path_not_approved", "artifact_path_refused")
    directory = ref.approved_root / source
    if not _SAFE_PATH.fullmatch(str(directory)):
        raise _fail("path_not_approved", "artifact_is_not_a_safe_directory")
    return directory


def _checked_config(
    request: object, declaration: ServingDeclaration, artifact: VerifiedArtifactRef
) -> dict[str, Any]:
    config = _check_request(request)
    _check_values(config)
    if not (
        _in_scope(artifact, config) and config["model_version_id"] in (artifact.model_version_id,)
    ):
        raise _fail("artifact_not_found", "artifact_not_found")
    _check_declaration(declaration, config)
    return config


def _assemble(
    config: dict[str, Any],
    declaration: ServingDeclaration,
    artifact: VerifiedArtifactRef,
    model_path: Path,
    resolved_adapters: Sequence[tuple[str, Path, str]],
    tool_call_parser: str | None = None,
) -> CompiledServingInputs:
    if tool_call_parser is not None and tool_call_parser not in TOOL_CALL_PARSERS:
        raise _fail("serving_value_invalid", "tool_call_parser_not_pinned")
    if tool_call_parser is not None:
        # FTF-1006-P2b-A3: the readiness probe's round trip asks for `MAX_TOKENS` output tokens
        # (tool_call_compatibility_validation, the one constant both read): a smaller cap would
        # truncate it and the deployment could never get ready, so it is refused here, at compile
        # (imported here: that module imports the controller, which imports this one)
        from workers.deploy.adapters.vllm_adapter.tool_call_compatibility_validation import (
            MAX_TOKENS as TOOL_CALL_MIN_OUTPUT_TOKENS,
        )

        if config["max_output_tokens"] < TOOL_CALL_MIN_OUTPUT_TOKENS:
            raise _fail("tool_call_output_cap_too_small", "output_cap_below_tool_call_round_trip")
    argv = [
        "--model", str(model_path),
        "--served-model-name", config["served_model_name"],
        "--host", config["host"],
        "--port", str(config["port"]),
        "--load-format", "safetensors",
        "--max-model-len", str(config["max_model_len"]),
        "--max-num-seqs", str(config["max_num_seqs"]),
        "--max-num-queued-reqs", str(config["max_num_queued_reqs"]),
        "--gpu-memory-utilization", repr(config["gpu_memory_utilization"]),
        "--dtype", config["dtype"],
        "--tensor-parallel-size", str(config["tensor_parallel_size"]),
        "--seed", str(config["seed"]),
        "--no-trust-remote-code",
        "--disable-prefix-caching",
        "--disable-log-requests",
        "--disable-fastapi-docs",
        "--disable-tokenizer-info-endpoint",
    ]  # fmt: skip
    namespace: dict[str, Any] = {
        "model": str(model_path),
        "served_model_name": [config["served_model_name"]],
        "host": config["host"],
        "port": config["port"],
        "load_format": "safetensors",
        "max_model_len": config["max_model_len"],
        "max_num_seqs": config["max_num_seqs"],
        "max_num_queued_reqs": config["max_num_queued_reqs"],
        "max_num_queued_tokens": config.get("max_num_queued_tokens"),
        "gpu_memory_utilization": config["gpu_memory_utilization"],
        "dtype": config["dtype"],
        "tensor_parallel_size": config["tensor_parallel_size"],
        "seed": config["seed"],
        "trust_remote_code": False,
        "enable_prefix_caching": False,
        "enable_log_requests": False,
        "disable_fastapi_docs": True,
        "enable_tokenizer_info_endpoint": False,
        "enforce_eager": config.get("enforce_eager", False),
        # must stay off / unset: no inline key, no tracing sink, no hub access, no media fetches,
        # no injected middleware, no Unix socket, no tokenizer or revision other than the model's
        "api_key": None,
        "otlp_traces_endpoint": None,
        "hf_token": None,
        "download_dir": None,
        "tokenizer": None,
        "revision": None,
        "code_revision": None,
        "hf_overrides": {},
        "allowed_local_media_path": "",
        "allowed_media_domains": None,
        "middleware": [],
        "uds": None,
        "enable_lora": None,
        "lora_modules": None,
    }
    if config.get("enforce_eager", False):
        argv.append("--enforce-eager")
    if "max_num_batched_tokens" in config:
        argv += ["--max-num-batched-tokens", str(config["max_num_batched_tokens"])]
        namespace["max_num_batched_tokens"] = config["max_num_batched_tokens"]
    if "max_num_queued_tokens" in config:
        argv += ["--max-num-queued-tokens", str(config["max_num_queued_tokens"])]
    if resolved_adapters:
        count = str(len(resolved_adapters))
        argv += ["--enable-lora", "--max-lora-rank", str(config["max_lora_rank"])]
        argv += ["--max-loras", count, "--max-cpu-loras", count]
        argv += ["--lora-modules", *(f"{n}={d}" for n, d, _ in resolved_adapters)]
        namespace["enable_lora"] = True
        namespace["max_lora_rank"] = config["max_lora_rank"]
        namespace["max_loras"] = len(resolved_adapters)
        namespace["lora_modules"] = [[n, str(d)] for n, d, _ in resolved_adapters]
    if tool_call_parser is not None:
        # FTF-1006-P2 (Section 36: the parser is part of the immutable serving configuration)
        argv += ["--enable-auto-tool-choice", "--tool-call-parser", tool_call_parser]
        namespace["enable_auto_tool_choice"] = True
        namespace["tool_call_parser"] = tool_call_parser
    engine = {
        key: namespace[key]
        for key in (
            "model",
            "served_model_name",
            "load_format",
            "trust_remote_code",
            "enable_prefix_caching",
            "max_model_len",
            "max_num_seqs",
            "max_num_queued_reqs",
            "max_num_queued_tokens",
            "gpu_memory_utilization",
            "dtype",
            "tensor_parallel_size",
            "seed",
            "enable_lora",
            "hf_overrides",
            "tokenizer",
            "revision",
        )
    }
    if resolved_adapters:
        engine["max_lora_rank"] = config["max_lora_rank"]
        engine["max_loras"] = len(resolved_adapters)
    compiled_argv = tuple(argv)
    check_vllm_arguments(compiled_argv, declaration)
    adapter_digests = {name: digest for name, _d, digest in resolved_adapters}
    front_limits = {key: config[key] for key in FRONT_LIMIT_KEYS}
    identity = {
        "argv": list(compiled_argv),
        "environment": dict(ENGINE_ENVIRONMENT),
        "api_key_secret_ref": declaration.api_key_secret_ref,
        "weights_digest": artifact.registry_weights_digest,
        "adapter_digests": adapter_digests,
        "vllm_version": VLLM_PINNED_VERSION,
        "deployment_id": config["deployment_id"],
        "front_limits": front_limits,
    }
    return CompiledServingInputs(
        argv=compiled_argv,
        environment=MappingProxyType(dict(ENGINE_ENVIRONMENT)),
        api_key_secret_ref=declaration.api_key_secret_ref,
        model_path=model_path,
        weights_digest=artifact.registry_weights_digest,
        adapter_digests=MappingProxyType(adapter_digests),
        expected_namespace=MappingProxyType(namespace),
        expected_engine=MappingProxyType(engine),
        serving_config_sha256=_sha256(_canonical(identity)),
        front_limits=MappingProxyType(front_limits),
        tool_call_parser=tool_call_parser,
    )


# -- the pinned release's own parser -------------------------------------------------------------


def _parse_probe_output(stdout: str) -> dict[str, Any]:
    lines = [line for line in stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise _fail("vllm_config_rejected", "parser_probe_produced_no_result")
    try:
        result: dict[str, Any] = json.loads(lines[-1])
    except ValueError:
        raise _fail("vllm_config_rejected", "parser_probe_produced_no_result") from None
    return result  # a line starting with "{" that parses is a JSON object


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", version)[:3])


def validate_with_pinned_vllm(
    compiled: CompiledServingInputs,
    *,
    engine_python: Path = ENGINE_PYTHON,
    lock_path: Path = ENGINE_LOCK_PATH,
    timeout: float = 300.0,
) -> PinnedParserResult:
    """Runs vLLM's own serve parser, pre-load checks and engine-argument mapping (pinned release,
    engine environment) on the compiled argv and fails closed on any change or refusal. The
    installed engine must be the locked wheel's content, file by file."""
    qualified = QUALIFIED_VLLM_WHEELS.get(verify_engine_lock(lock_path)["wheel_sha256"])
    if qualified is None:
        raise _fail("component_lock_mismatch", "locked_wheel_not_qualified")
    if not engine_python.is_file():
        raise VllmServingConfigError(
            "vllm_engine_not_installed", "pinned_engine_environment_absent", state=STATE_BLOCKED
        )
    payload: dict[str, object] = {
        "argv": list(compiled.argv),
        "namespace_keys": sorted(compiled.expected_namespace),
        "engine_keys": sorted(compiled.expected_engine),
    }
    if compiled.tool_call_parser is not None:
        # FTF-1006-P2: also ask the release for its own tool-call parser registry
        payload["tool_parsers"] = True
    with tempfile.TemporaryDirectory(prefix="vllm-probe-") as home:
        environment = {
            **compiled.environment,
            "HOME": home,
            "PATH": "/usr/bin:/bin",
            # parse-only: lets the parser compute its device-dependent defaults without a GPU
            "VLLM_TARGET_DEVICE": "cpu",
        }
        try:
            completed = subprocess.run(  # noqa: S603 - fixed interpreter and script, no shell
                [str(engine_python), "-I", str(PROBE_SCRIPT)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=environment,
                cwd=home,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise VllmServingConfigError(
                "vllm_engine_not_installed", "pinned_engine_did_not_run", state=STATE_BLOCKED
            ) from None
    result = _parse_probe_output(completed.stdout)
    if result.get("vllm_version") not in _PINNED:
        raise _fail("vllm_version_mismatch", "installed_engine_is_not_the_pinned_release")
    if _version_tuple(str(result.get("setuptools_version", ""))) < MIN_SETUPTOOLS:
        raise _fail("vllm_version_mismatch", "engine_environment_holds_unpatched_setuptools")
    if result.get("installed") != {"record_sha256": qualified[1], "files_intact": True}:
        raise _fail("vllm_version_mismatch", "installed_engine_is_not_the_locked_wheel")
    if completed.returncode != 0 or result.get("ok") is not True:
        raise _fail("vllm_config_rejected", "pinned_parser_refused_the_configuration")
    if result.get("switches") != dict(_EXPECTED_SWITCHES):
        raise _fail("vllm_config_drifted", "engine_switch_not_in_required_state")
    if result.get("namespace") != dict(compiled.expected_namespace):
        raise _fail("vllm_config_drifted", "parser_changed_an_emitted_value")
    if result.get("engine") != dict(compiled.expected_engine):
        raise _fail("vllm_config_drifted", "engine_arguments_changed_an_emitted_value")
    listed = result.get("tool_parsers")
    registered = (
        tuple(listed) if type(listed) is list and all(type(name) is str for name in listed) else ()
    )
    if compiled.tool_call_parser is not None and compiled.tool_call_parser not in registered:
        # FTF-1006-P2: the pinned release's own registry does not know the compiled parser (or
        # did not report its registry): never launched with it
        raise _fail("vllm_config_rejected", "tool_call_parser_not_registered_in_pinned_engine")
    return PinnedParserResult(
        record_sha256=qualified[1],
        vllm_version=result["vllm_version"],
        setuptools_version=result["setuptools_version"],
        namespace=MappingProxyType(result["namespace"]),
        engine=MappingProxyType(result["engine"]),
        switches=MappingProxyType(result["switches"]),
        tool_parsers=registered,
    )


# -- the engine lock -----------------------------------------------------------------------------


def verify_engine_lock(lock_path: Path = ENGINE_LOCK_PATH) -> dict[str, Any]:
    """Reads the engine lock: exactly one vLLM, the pinned release, one manylinux x86_64 wheel,
    patched setuptools. Returns the facts the lock entry is built from."""
    try:
        lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise _fail("component_lock_mismatch", "engine_lock_unreadable") from None
    packages = [p for p in lock.get("package", []) if p.get("source", {}).get("registry")]
    vllm = [p for p in packages if p.get("name") == "vllm"]
    if len(vllm) != 1 or vllm[0].get("version") not in _PINNED:
        raise _fail("component_lock_mismatch", "engine_lock_does_not_pin_the_release")
    wheels = [
        w for w in vllm[0].get("wheels", []) if re.search(r"manylinux[^/]*x86_64\.whl$", w["url"])
    ]
    if len(wheels) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", wheels[0].get("hash", "")):
        raise _fail("component_lock_mismatch", "engine_wheel_not_pinned_by_digest")
    versions = {p["name"]: p["version"] for p in packages}
    others = dict(versions)
    del others["vllm"]
    if _version_tuple(versions.get("setuptools", "0")) < MIN_SETUPTOOLS:
        raise _fail("component_lock_mismatch", "engine_lock_holds_unpatched_setuptools")
    return {
        "package_version": vllm[0]["version"],
        "wheel_sha256": wheels[0]["hash"].removeprefix("sha256:"),
        "dependencies": sorted(f"{n}=={v}" for n, v in others.items()),
    }


def build_vllm_lock_entry(facts: Mapping[str, Any]) -> dict[str, Any]:
    """The vllm `$defs/componentVersionLock` entry of spec/component-lock.schema.json."""
    policy = {
        "environment": dict(ENGINE_ENVIRONMENT),
        "allowed_options": sorted(_ARG_CHECKS),
        "flags": sorted(_FLAGS),
        "required_flags": sorted(_REQUIRED_FLAGS),
    }
    return {
        "component_key": COMPONENT_KEY,
        "package_version": facts["package_version"],
        "image_digest": f"sha256:{facts['wheel_sha256']}",
        "dependencies": list(facts["dependencies"]),
        "configuration_digest": f"sha256:{_sha256(_canonical(policy))}",
        "supported_api_versions": ["openai/v1/models", "openai/v1/chat/completions"],
        "source_license_evidence": (
            "Apache-2.0 https://raw.githubusercontent.com/vllm-project/vllm/v0.34.0/LICENSE"
        ),
        "qualification_status": "pending",
    }
