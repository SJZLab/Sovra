"""FTF-1005 -- serving health checks: the Factory's own liveness/readiness adapter around the pinned
vLLM engine (FINE_TUNING_FACTORY_RELEASE_1.md Sections 34-36, 77).

Refined from the packet path `services/serving-controller/vllm/serving_health_checks.py`; it sits
beside the FTF-1003 controller that calls it (`ServingController` uses `ServingHealthChecks` as its
default probe).

Two questions, never merged (Section 36: "readiness requires the intended artifact loaded plus a
bounded uncached inference probe, not only process liveness"):

  live   the engine's OWN native health endpoint answers 200. Which endpoint is a fact about the
         pinned engine release, taken from `NATIVE_HEALTH_PATHS` (keyed by the exact pinned
         version); a version with no entry is refused at construction -- the endpoint is never
         assumed. An endpoint that also answers 200 for a path the engine does not have (a
         catch-all front, a proxy, a stub) proves nothing and is not live
         (`native_health_not_discriminating`).
  ready  live AND the engine refuses an unauthenticated `/v1/models` (401; a 200 is `unsafe`), the
         authenticated listing is exactly the served name, and one bounded, uncached chat completion
         answers like an engine that really ran the model: the response names the served model, one
         assistant choice with a finish reason, and usage that counts at least one prompt and one
         completion token with no cached prompt tokens. A process that is alive and answers
         `/health` but cannot produce that is `live` and not `ready`.

What the controller uses (through `probe`): `ready`, and `unsafe` (which ends the deployment). The
report's `live` is computed and reported per check, but the controller's own `/health/live` is
PROCESS liveness (its supervised engine process is running), not this engine-native answer.

Limits, stated: the discrimination request runs once per engine address for the life of this
object (one controller, one deployment), so an engine replaced at the same address is not
re-discriminated; and since each step's socket operations are bounded (`_PROBE_TIMEOUT_S`), an
engine whose every step answers just under that bound stays ready for up to the controller's
readiness window (interval + len(PROBE_STEPS) x 10 s); a probe that takes longer than the window
lets readiness go stale (fails closed).

Every report is content-free: codes and per-step timings only, never a prompt, an answer, a key or a
response body.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from workers.deploy.adapters.vllm_adapter.serving_config_compiler import VLLM_PINNED_VERSION
from workers.deploy.adapters.vllm_adapter.vllm_serving_controller import (
    ProbeResult,
    _http,
    _json,
)

__all__ = [
    "NATIVE_HEALTH_PATHS",
    "PROBE_STEPS",
    "HealthReport",
    "NativeHealthUnsupported",
    "ServingHealthChecks",
    "native_health_path",
]

# The native health route of each engine release this Factory has pinned: the pinned release's
# supported API (`vllm serve` OpenAI server `GET /health`), not an invented endpoint.
NATIVE_HEALTH_PATHS: Final[Mapping[str, str]] = {VLLM_PINNED_VERSION: "/health"}

_FINISH_REASONS: Final = frozenset({"stop", "length"})

# Every request one probe round can make, in order (the discrimination request runs once per
# endpoint). The controller's readiness window is derived from this count
# (`vllm_serving_controller.readiness_window_s`), so a step added here widens it.
PROBE_STEPS: Final = (
    "native_health",
    "models_unauthenticated",
    "models",
    "inference_smoke",
    "native_health_discrimination",
)


class NativeHealthUnsupported(ValueError):
    """The engine version has no recorded native health endpoint (never assumed)."""

    def __init__(self, version: str) -> None:
        super().__init__("native_health_unsupported")
        self.version = version


def native_health_path(version: str) -> str:
    path = NATIVE_HEALTH_PATHS.get(version)
    if path is None:
        raise NativeHealthUnsupported(version)
    return path


@dataclass(frozen=True)
class HealthReport:
    live: bool
    ready: bool
    code: str
    unsafe: bool = False
    steps: tuple[tuple[str, int], ...] = ()  # (step, elapsed milliseconds)

    def to_dict(self) -> dict[str, object]:
        return {
            "live": self.live,
            "ready": self.ready,
            "code": self.code,
            "unsafe": self.unsafe,
            "steps": [{"step": name, "elapsed_ms": ms} for name, ms in self.steps],
        }


def _count(value: object) -> int:
    return value if type(value) is int else 0


class ServingHealthChecks:
    """`EngineProbe` (FTF-1003) with the liveness/readiness split of Section 36."""

    def __init__(
        self,
        engine_version: str = VLLM_PINNED_VERSION,
        http: Callable[..., tuple[int, bytes]] = _http,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._native = native_health_path(engine_version)
        self._http = http
        self._clock = clock
        self._discriminating: set[str] = set()

    def probe(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> ProbeResult:
        report = self.check(endpoint, served_model_name, api_key, engine)
        return ProbeResult(report.ready, report.code, report.unsafe)

    def check(
        self, endpoint: str, served_model_name: str, api_key: str, engine: str | None = None
    ) -> HealthReport:
        """`endpoint` is the serving address (FTF-1003-P3: the bounded front); `engine` is the
        engine's own loopback address, where its native health route and the discrimination
        request go (the front never forwards them). None = the engine answers on `endpoint`."""
        steps: list[tuple[str, int]] = []

        def timed(step: str, *args: Any, **kwargs: Any) -> tuple[int, bytes]:
            started = self._clock()
            answer = self._http(*args, **kwargs)
            steps.append((step, max(0, round((self._clock() - started) * 1000))))
            return answer

        def report(live: bool, ready: bool, code: str, unsafe: bool = False) -> HealthReport:
            return HealthReport(live, ready, code, unsafe, tuple(steps))

        base = f"http://{endpoint}"
        native = f"http://{engine or endpoint}"
        status, _ = timed("native_health", "GET", f"{native}{self._native}")
        if status != 200:
            return report(False, False, "engine_health_unavailable")
        status, _ = timed("models_unauthenticated", "GET", f"{base}/v1/models")
        if status != 401:
            if status == 200:
                return report(True, False, "authentication_not_enforced", unsafe=True)
            return report(True, False, "engine_api_unavailable")
        auth = {"Authorization": f"Bearer {api_key}"}
        status, body = timed("models", "GET", f"{base}/v1/models", headers=auth)
        listing = _json(body) if status == 200 else None
        data = listing.get("data") if isinstance(listing, dict) else None
        ids = [m.get("id") for m in data if isinstance(m, dict)] if isinstance(data, list) else None
        if ids != [served_model_name] or len(data or []) != 1:
            return report(True, False, "served_model_missing")
        nonce = secrets.token_hex(16)
        request = {
            "model": served_model_name,
            "messages": [{"role": "user", "content": f"readiness probe {nonce}"}],
            "max_tokens": 1,
            "temperature": 0,
        }
        status, body = timed(
            "inference_smoke",
            "POST",
            f"{base}/v1/chat/completions",
            headers={**auth, "Content-Type": "application/json"},
            body=json.dumps(request).encode(),
        )
        code = self._smoke_code(_json(body) if status == 200 else None, served_model_name)
        if code is not None:
            return report(True, False, code)
        # once per endpoint (it describes the endpoint, not a probe; the controller's freshness
        # window covers a round that includes it): a "health" route that answers 200 for a route the
        # engine does not have is no proof
        if native not in self._discriminating:
            absent = f"{native}/{self._native.strip('/')}-{secrets.token_hex(8)}"
            status, _ = timed("native_health_discrimination", "GET", absent)
            if status != 404:  # 200 = catch-all; 0 = no answer: neither proves the route is real
                return report(False, False, "native_health_not_discriminating")
            self._discriminating.add(native)
        return report(True, True, "ready")

    @staticmethod
    def _smoke_code(answer: object, served_model_name: str) -> str | None:
        """None when the answer is that of an engine that ran the model; else the failure code."""
        failed = "inference_probe_failed"
        if not isinstance(answer, dict) or answer.get("model") != served_model_name:
            return failed
        choices = answer.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            return failed
        message = choices[0].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return failed
        if choices[0].get("finish_reason") not in _FINISH_REASONS:
            return failed
        usage = answer.get("usage")
        if not isinstance(usage, dict):
            return failed
        if _count(usage.get("prompt_tokens")) < 1 or _count(usage.get("completion_tokens")) < 1:
            return failed
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict) and _count(details.get("cached_tokens")) > 0:
            return "inference_probe_cached"
        return None
