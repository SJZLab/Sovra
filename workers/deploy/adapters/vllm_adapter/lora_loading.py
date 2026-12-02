"""FTF-1004 -- LoRA loading: a verified base plus approved adapters loaded at startup, and the
readiness proof that the engine serves each adapter on its own route.

vLLM is the reused serving engine; the Factory owns the policy and evidence layer around it
(docs/architecture/REFERENCE_REPOSITORIES.md). FTF-1003-P1's compiler already refuses an adapter of
another scope, another base digest, an unverified digest or a rank above the declared ceiling. This
module adds what a ready adapter endpoint needs on top (FINE_TUNING_FACTORY_RELEASE_1.md Sections
34 and 36):

  1. `verify_lora_loading`: before launch, each adapter's recorded binding is checked against the
     artifact itself -- the PEFT type is LoRA, the rank equals the DECLARED rank exactly (a lower
     rank than the one the evaluation measured is a different adapter), no tokenizer additions or
     extra saved modules ride along (vLLM cannot load them), and the chat template the adapter
     carries (if any) is the base's, whose sha256 is the one the binding recorded.
  2. `LoraEngineProbe`: the readiness probe for a deployment with adapters. It requires the engine
     to answer only with authentication, to list EXACTLY the base and the approved adapters (an
     unexpected loaded adapter is refused), each adapter marked as a child of the served base, and
     to answer a deterministic request on each route: the answer names the requested route, the
     adapter's output equals the approved reference output (parity) and differs from the base's
     (the adapter is applied, not silently ignored).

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
    "PARITY_PROMPT",
    "LoraAdapterBinding",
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
# (the output must be reproducible to be compared with the approved reference).
PARITY_PROMPT: Final = "Reply with the single word that names your route."
_PARITY_MAX_TOKENS: Final = 16
_DIGEST_HEX: Final = re.compile(r"[0-9a-f]{64}")
_NAME: Final = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# Files that add vocabulary or special tokens; a LoRA adapter cannot carry them in vLLM.
_TOKENIZER_ADDITION_FILES: Final = frozenset(
    {"added_tokens.json", "tokenizer.json", "tokenizer.model", "vocab.json", "merges.txt"}
)


def _fail(code: str, reason: str) -> VllmServingConfigError:
    return VllmServingConfigError(code, reason)


def output_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LoraAdapterBinding:
    """What the approval recorded for one adapter, checked against the artifact and the engine."""

    name: str
    declared_rank: int
    base_chat_template_sha256: str
    reference_output_sha256: str  # sha256 of the approved greedy answer to PARITY_PROMPT


@dataclass(frozen=True)
class LoraLoadingPlan:
    served_model_name: str
    adapters: tuple[LoraAdapterBinding, ...]
    base_output_sha256: str  # sha256 of the base model's greedy answer to PARITY_PROMPT


# -- before launch -------------------------------------------------------------------------------


def _template_sha256(directory: Path) -> str | None:
    """sha256 of the chat template in `tokenizer_config.json` (the registry's own hash), or None
    when the directory carries none."""
    path = directory / "tokenizer_config.json"
    if not path.is_file():
        return None
    template = _read_json(path).get("chat_template")
    if template is None:
        return None
    if type(template) is not str:
        raise _fail("adapter_config_invalid", "chat_template_is_not_text")
    return hashlib.sha256(template.encode("utf-8")).hexdigest()


def verify_lora_loading(
    request: Mapping[str, Any],
    *,
    artifact: VerifiedArtifactRef,
    adapters: Sequence[ApprovedAdapterRef],
    declaration: ServingDeclaration,
    bindings: Sequence[LoraAdapterBinding],
) -> None:
    """Refuses a deployment whose requested adapters do not match their recorded bindings. Runs
    after (and in addition to) the compiler's own scope, digest and rank-ceiling checks."""
    names = request.get("adapters", [])
    if type(names) is not list:
        raise _fail("adapter_config_invalid", "adapters_must_be_a_list")
    by_binding: dict[str, LoraAdapterBinding] = {}
    for binding in bindings:
        if binding.name in by_binding or _NAME.fullmatch(binding.name) is None:
            raise _fail("adapter_config_invalid", "binding_names_invalid")
        by_binding[binding.name] = binding
    if set(by_binding) != set(names):
        # a binding for an adapter that is not requested, or an adapter with no binding
        raise _fail("adapter_not_approved", "adapter_set_differs_from_bindings")
    approved = {ref.name: ref for ref in adapters if _in_scope(ref, request)}
    base_directory = _verified_directory(artifact, declaration)
    base_template = _template_sha256(base_directory)
    for name in names:
        binding = by_binding[name]
        ref = approved.get(name)
        if ref is None:
            raise _fail("adapter_not_approved", "adapter_not_approved_for_this_scope")
        if not hmac.compare_digest(ref.base_weights_digest, artifact.registry_weights_digest):
            raise _fail("adapter_not_approved", "adapter_not_approved_for_this_base")
        if (
            base_template is None
            or _DIGEST_HEX.fullmatch(binding.base_chat_template_sha256) is None
            or not hmac.compare_digest(base_template, binding.base_chat_template_sha256)
        ):
            raise _fail("adapter_template_mismatch", "binding_template_differs_from_base")
        directory = _verified_directory(ref, declaration)
        config = _read_json(directory / "adapter_config.json")
        if config.get("peft_type") != "LORA":
            raise _fail("adapter_config_invalid", "adapter_is_not_lora")
        rank = config.get("r")
        if type(rank) is not int or type(binding.declared_rank) is not int or rank < 1:
            raise _fail("adapter_config_invalid", "adapter_rank_unreadable")
        if rank != binding.declared_rank or rank > request.get("max_lora_rank", 0):
            raise _fail("adapter_rank_mismatch", "adapter_rank_differs_from_declared")
        if config.get("modules_to_save"):
            raise _fail("adapter_tokenizer_additions_refused", "adapter_saves_extra_modules")
        if any((directory / file).exists() for file in _TOKENIZER_ADDITION_FILES):
            raise _fail("adapter_tokenizer_additions_refused", "adapter_carries_tokenizer_files")
        template = _template_sha256(directory)
        if template is not None and not hmac.compare_digest(template, base_template):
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
                "max_tokens": _PARITY_MAX_TOKENS,
                "temperature": 0,
                "seed": 0,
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

    def probe(self, endpoint: str, served_model_name: str, api_key: str) -> ProbeResult:
        plan = self._plan
        if served_model_name != plan.served_model_name:
            return ProbeResult(False, "served_model_missing")
        base = f"http://{endpoint}"
        status, _ = self._http("GET", f"{base}/health")
        if (status == 200):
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
        parents = {m.get("id"): m.get("parent") for m in data}
        expected = {plan.served_model_name, *(a.name for a in plan.adapters)}
        if len(data) != len(parents) or set(parents) != expected:
            return ProbeResult(False, "adapter_set_unexpected")
        if parents[plan.served_model_name] is not None:
            return ProbeResult(False, "served_model_missing")
        if any(parents[a.name] != plan.served_model_name for a in plan.adapters):
            return ProbeResult(False, "adapter_not_a_child_of_base")
        base_answer = self._answer(base, auth, plan.served_model_name)
        if base_answer is None or base_answer[0] != plan.served_model_name:
            return ProbeResult(False, "inference_probe_failed")
        base_hash = output_sha256(base_answer[1])
        if not hmac.compare_digest(base_hash, plan.base_output_sha256):
            return ProbeResult(False, "base_output_parity_failed")
        for adapter in plan.adapters:
            answer = self._answer(base, auth, adapter.name)
            if answer is None or answer[0] != adapter.name:
                return ProbeResult(False, "adapter_route_unverified")
            digest = output_sha256(answer[1])
            if hmac.compare_digest(digest, base_hash):
                return ProbeResult(False, "adapter_not_applied")
            if not hmac.compare_digest(digest, adapter.reference_output_sha256):
                return ProbeResult(False, "adapter_output_parity_failed")
        return ProbeResult(True, "ready")
