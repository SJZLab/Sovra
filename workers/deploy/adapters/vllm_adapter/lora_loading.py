"""FTF-1004 -- LoRA loading: a verified base plus approved adapters loaded at startup, and the
readiness proof that the engine serves each adapter on its own route.

vLLM is the reused serving engine; the Factory owns the policy and evidence layer around it
(docs/architecture/REFERENCE_REPOSITORIES.md). FTF-1003-P1's compiler already refuses an adapter of
another scope, another base digest, an unverified digest or a rank above the declared ceiling. This
module adds what a ready adapter endpoint needs on top (FINE_TUNING_FACTORY_RELEASE_1.md Sections
34 and 36):

  1. `verify_lora_loading`: before launch, each adapter is checked against its OWN verified files
     (nothing a request claims is trusted) -- the PEFT type is LoRA, the rank in
     `adapter_config.json` is the rank of every LoRA tensor in the weights and within the declared
     ceiling, no tokenizer additions or extra saved modules ride along (vLLM cannot load them),
     and the chat template the adapter carries (if any) is the base's.
  2. `LoraEngineProbe`: the readiness probe for a deployment with adapters. It requires the engine
     to answer only with authentication, to list EXACTLY the base and the approved adapters (an
     unexpected loaded adapter is refused), each adapter marked as a child of the served base, and
     to answer a deterministic request on each route: the answer names the requested route,
     differs from the base's (the adapter is applied, not silently ignored) and differs from every
     other adapter route's (two names aliased to one set of weights never read ready).

NOT proven here: that a route's output equals an APPROVED reference output. Nothing stores one
today (follow-up FTF-1004-F1: the reference belongs with the evaluation run that qualified the
adapter). Readiness shows each route is a distinct adapter of the served base, not which answer
it was approved for.

Every refusal is a typed `VllmServingConfigError` carrying a static code; no configuration value or
model output appears in it. Adapters are never loaded at runtime (Section 36). Serving on a real GPU
is owed on real hardware (docs/certifications/gpu-owed.md).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from workers.deploy.adapters.vllm_adapter.serving_config_compiler import (
    ApprovedAdapterRef,
    ServingDeclaration,
    VerifiedArtifactRef,
    VllmServingConfigError,
    _in_scope,
    _read_json,
    _verified_directory,
)
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
    ProbeResult,
    _http,
    _json,
)

__all__ = [
    "LORA_LOADING_ERROR_CODES",
    "PARITY_DECODING",
    "PARITY_PROMPT",
    "LoraEngineProbe",
    "LoraLoadingPlan",
    "output_sha256",
    "verify_lora_loading",
]

LORA_LOADING_ERROR_CODES: Final = (
    "adapter_config_invalid",
    "adapter_not_approved",
    "adapter_rank_mismatch",
    "adapter_template_mismatch",
    "adapter_tokenizer_additions_refused",
)

# The fixed request every route answers at readiness: greedy decoding, a bounded answer, no nonce
# (the routes' outputs must be reproducible to be compared with each other).
PARITY_PROMPT: Final = "Reply with the single word that names your route."
_PARITY_MAX_TOKENS: Final = 16
# Its decoding (FTF-0716-P2 records an adapter's reference answer under exactly these).
PARITY_DECODING: Final[Mapping[str, int]] = MappingProxyType(
    {"max_tokens": _PARITY_MAX_TOKENS, "temperature": 0, "seed": 0}
)
_NAME: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# The only files an adapter directory may carry. Anything else (vocabulary, sentencepiece or tekken
# files, special-token maps, code) could change what the engine tokenizes or renders.
_ADAPTER_FILES: Final = frozenset(
    {
        "adapter_config.json",
        "adapter_model.safetensors",
        "README.md",
        "LICENSE",
        "tokenizer_config.json",
        "chat_template.jinja",
        "chat_template.json",
    }
)
# FTF-0716-P3 (ruled 2026-12-18): tokenizer files an adapter directory may also carry, but only
# when each is sha256-identical to the same-named file of the served base's verified directory (a
# factory package carries the base's own tokenizer, FTF-0715): identical files cannot change what
# the engine tokenizes. A base without the file, or any difference, is refused as before.
_BASE_IDENTICAL_FILES: Final = ("tokenizer.json", "tokenizer_config.json")
_TOKENIZER_CONFIG_ADDITIONS: Final = frozenset(
    {"added_tokens_decoder", "additional_special_tokens", "extra_special_tokens"}
)
# LoRA settings that change the effective rank or touch more than the declared low-rank update.
_REFUSED_CONFIG_FLAGS: Final = ("rank_pattern", "alpha_pattern", "trainable_token_indices")
_REFUSED_TARGETS: Final = frozenset({"embed_tokens", "lm_head"})
_HEADER_MAX_BYTES: Final = 8 * 1024 * 1024


def _fail(code: str, reason: str) -> VllmServingConfigError:
    return VllmServingConfigError(code, reason)


def output_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LoraLoadingPlan:
    """What readiness must find: the base's served name and the adapters' route names."""

    served_model_name: str
    adapters: tuple[str, ...]


# -- before launch -------------------------------------------------------------------------------


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _template_sha256(directory: Path) -> str | None:
    """sha256 of the chat template a directory carries (`chat_template.jinja`, `chat_template.json`
    or `tokenizer_config.json`, the registry's own hash), or None when it carries none. Two sources
    with different templates are a mismatch in themselves."""
    found: dict[str, None] = {}  # ordered, so the first source is deterministic
    jinja = directory / "chat_template.jinja"
    if jinja.is_file():
        try:
            found[_text_sha256(jinja.read_text(encoding="utf-8"))] = None
        except (OSError, ValueError):
            raise _fail("adapter_config_invalid", "chat_template_unreadable") from None
    for name in ("chat_template.json", "tokenizer_config.json"):
        path = directory / name
        if not path.is_file():
            continue
        template = _read_json(path).get("chat_template")
        if template is None:
            continue
        if type(template) is not str:
            raise _fail("adapter_config_invalid", "chat_template_is_not_text")
        found[_text_sha256(template)] = None
    if len(found) > 1:
        raise _fail("adapter_template_mismatch", "template_sources_disagree")
    return next(iter(found), None)


def _lora_tensor_ranks(weights: Path) -> set[int]:
    """The rank of every lora_A / lora_B tensor in a safetensors file, from its header only."""
    try:
        with weights.open("rb") as handle:
            raw_length = handle.read(8)
            length = int.from_bytes(raw_length, "little")
            if len(raw_length) != 8 or length > _HEADER_MAX_BYTES:
                raise ValueError
            header = json.loads(handle.read(length))
    except (OSError, ValueError):
        raise _fail("adapter_config_invalid", "adapter_weights_unreadable") from None
    ranks: set[int] = set()
    if type(header) is not dict:
        raise _fail("adapter_config_invalid", "adapter_weights_unreadable")
    for key, entry in header.items():
        if key == "__metadata__":
            continue
        shape = entry.get("shape") if type(entry) is dict else None
        if type(shape) is not list or len(shape) != 2 or not all(type(d) is int for d in shape):
            raise _fail("adapter_config_invalid", "adapter_weights_unreadable")
        if "lora_A" in key:
            ranks.add(shape[0])
        elif "lora_B" in key:
            ranks.add(shape[1])
    return ranks


def _file_sha256(path: Path) -> str | None:
    """sha256 of a file, or None when there is none to read (absent, a directory): both
    directories are FTF-0304-verified, so there are no links in them."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _identical_to_base(directory: Path, base_directory: Path) -> frozenset[str]:
    """The `_BASE_IDENTICAL_FILES` the adapter directory carries that are byte-identical to the
    served base's own verified files of the same name (compared with the BASE's copy, never the
    adapter's own)."""
    same = set()
    for name in _BASE_IDENTICAL_FILES:
        mine, base = _file_sha256(directory / name), _file_sha256(base_directory / name)
        if mine is not None and base is not None and hmac.compare_digest(mine, base):
            same.add(name)
    return frozenset(same)


def verify_lora_loading(
    request: Mapping[str, Any],
    *,
    artifact: VerifiedArtifactRef,
    adapters: Sequence[ApprovedAdapterRef],
    declaration: ServingDeclaration,
) -> None:
    """Refuses a deployment whose requested adapters are not exactly the approved ones, each a
    plain LoRA of the served base as its own verified files say. Runs in addition to the
    compiler's own scope, digest and rank-ceiling checks."""
    names = request.get("adapters", [])
    if type(names) is not list or not all(type(n) is str for n in names):
        raise _fail("adapter_config_invalid", "adapters_must_be_a_list")
    ceiling = request.get("max_lora_rank", 0)
    if (
        type(ceiling) is not int
        or type(request.get("organization_id")) is not str
        or type(request.get("project_id")) is not str
    ):
        raise _fail("adapter_config_invalid", "request_scope_or_ceiling_invalid")
    if not _in_scope(artifact, request):
        raise _fail("adapter_not_approved", "base_artifact_outside_request_scope")
    if len(set(names)) != len(names) or any(_NAME.fullmatch(name) is None for name in names):
        raise _fail("adapter_config_invalid", "adapter_names_invalid")
    in_scope = [ref for ref in adapters if _in_scope(ref, request)]
    approved = {ref.name: ref for ref in in_scope}
    if len(approved) != len(in_scope):
        raise _fail("adapter_not_approved", "adapter_name_is_ambiguous")
    if set(approved) != set(names) or len(in_scope) != len(adapters):
        # an approved adapter that is not requested, a requested one that is not approved, or one
        # of another scope handed in: the set served is exactly the set requested and approved
        raise _fail("adapter_not_approved", "adapter_set_differs_from_approved")
    versions = [ref.model_version_id for ref in in_scope]
    # compared in normal form: `adapters/x` and `adapters/./x` are one location
    locations = [str(ref.approved_root / ref.source_uri) for ref in in_scope]
    if len(set(versions)) != len(versions) or len(set(locations)) != len(locations):
        # two route names for one version or one directory: one set of weights under two names
        raise _fail("adapter_not_approved", "adapter_served_under_two_names")
    base_directory = _verified_directory(artifact, declaration)
    base_template = _template_sha256(base_directory)
    for name in names:
        ref = approved[name]
        if not hmac.compare_digest(ref.base_weights_digest, artifact.registry_weights_digest):
            raise _fail("adapter_not_approved", "adapter_not_approved_for_this_base")
        directory = _verified_directory(ref, declaration)
        config = _read_json(directory / "adapter_config.json")
        if config.get("peft_type") != "LORA":
            raise _fail("adapter_config_invalid", "adapter_is_not_lora")
        rank = config.get("r")
        if type(rank) is not int or rank < 1:
            raise _fail("adapter_config_invalid", "adapter_rank_unreadable")
        if rank > ceiling:
            raise _fail("adapter_rank_mismatch", "adapter_rank_above_declared_ceiling")
        if config.get("modules_to_save"):
            raise _fail("adapter_tokenizer_additions_refused", "adapter_saves_extra_modules")
        if config.get("use_dora") or any(config.get(flag) for flag in _REFUSED_CONFIG_FLAGS):
            raise _fail("adapter_config_invalid", "adapter_changes_the_effective_rank")
        targets = config.get("target_modules")
        listed = targets if type(targets) is list else [targets]
        if any(type(t) is str and t.rsplit(".", 1)[-1] in _REFUSED_TARGETS for t in listed):
            raise _fail("adapter_config_invalid", "adapter_targets_embeddings")
        identical = _identical_to_base(directory, base_directory)
        if {entry.name for entry in directory.iterdir()} - _ADAPTER_FILES - identical:
            raise _fail("adapter_tokenizer_additions_refused", "adapter_carries_unlisted_files")
        tokenizer_config = directory / "tokenizer_config.json"
        if (
            tokenizer_config.is_file()
            and "tokenizer_config.json" not in identical
            and not _TOKENIZER_CONFIG_ADDITIONS.isdisjoint(_read_json(tokenizer_config))
        ):
            raise _fail("adapter_tokenizer_additions_refused", "adapter_adds_tokens")
        if _lora_tensor_ranks(directory / "adapter_model.safetensors") != {rank}:
            raise _fail("adapter_rank_mismatch", "adapter_tensor_ranks_differ_from_its_config")
        template = _template_sha256(directory)
        if template is not None and (
            base_template is None or not hmac.compare_digest(template, base_template)
        ):
            raise _fail("adapter_template_mismatch", "adapter_template_differs_from_base")


# -- readiness -----------------------------------------------------------------------------------


class LoraEngineProbe:
    """`EngineProbe` for a deployment with adapters (Section 36: readiness needs the intended
    artifact loaded plus a bounded inference probe; never process liveness alone)."""

    def __init__(
        self,
        plan: LoraLoadingPlan,
        http: Callable[..., tuple[int, bytes]] = _http,
    ) -> None:
        self._plan = plan
        self._http = http

    def _answer(self, base: str, headers: Mapping[str, str], route: str) -> tuple[str, str] | None:
        body = json.dumps(
            {
                "model": route,
                "messages": [{"role": "user", "content": PARITY_PROMPT}],
                **PARITY_DECODING,
            }
        ).encode()
        status, raw = self._http(
            "POST",
            f"{base}/v1/chat/completions",
            headers={**headers, "Content-Type": "application/json"},
            body=body,
        )
        answer = _json(raw) if status == 200 else None
        choices = answer.get("choices") if isinstance(answer, dict) else None
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return None
        message = choices[0].get("message")
        content = message.get("content") if isinstance(message, dict) else None
        model = answer.get("model") if isinstance(answer, dict) else None
        if type(content) is not str or type(model) is not str:
            return None
        return model, content

    def probe(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> ProbeResult:
        """The engine's own `/health` on its loopback address (`engine`), then the listing and
        one deterministic answer per route through the serving address (the bounded front)."""
        plan = self._plan
        if served_model_name != plan.served_model_name:
            return ProbeResult(False, "served_model_missing")
        base = f"http://{endpoint}"
        status, _ = self._http("GET", f"http://{engine or endpoint}/health")
        if status != 200:
            return ProbeResult(False, "engine_health_unavailable")
        status, _ = self._http("GET", f"{base}/v1/models")
        if status != 401:
            if status == 200:
                return ProbeResult(False, "authentication_not_enforced", unsafe=True)
            return ProbeResult(False, "engine_api_unavailable")
        auth = {"Authorization": f"Bearer {api_key}"}
        status, raw = self._http("GET", f"{base}/v1/models", headers=auth)
        listing = _json(raw) if status == 200 else None
        data = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(data, list) or not all(isinstance(m, dict) for m in data):
            return ProbeResult(False, "served_model_missing")
        if not all(type(m.get("id")) is str for m in data):
            return ProbeResult(False, "adapter_set_unexpected")
        parents = {m["id"]: m.get("parent") for m in data}
        expected = {plan.served_model_name, *plan.adapters}
        if len(data) != len(parents) or set(parents) != expected:
            return ProbeResult(False, "adapter_set_unexpected")
        if parents[plan.served_model_name] is not None:
            return ProbeResult(False, "served_model_missing")
        if any(parents[name] != plan.served_model_name for name in plan.adapters):
            return ProbeResult(False, "adapter_not_a_child_of_base")
        base_answer = self._answer(base, auth, plan.served_model_name)
        if base_answer is None or base_answer[0] != plan.served_model_name:
            return ProbeResult(False, "inference_probe_failed")
        seen = {output_sha256(base_answer[1])}
        for name in plan.adapters:
            answer = self._answer(base, auth, name)
            if answer is None or answer[0] != name:
                return ProbeResult(False, "adapter_route_unverified")
            answers = len(seen)
            seen.add(output_sha256(answer[1]))
            if len(seen) == answers:
                # the base's answer (the adapter is not applied) or another route's (two names
                # on one set of weights) added nothing new: never ready
                return ProbeResult(False, "adapter_not_applied")
        return ProbeResult(True, "ready")
