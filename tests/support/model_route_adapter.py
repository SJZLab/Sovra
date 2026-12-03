"""A test-only model-calling adapter for FTF-0614-P3 proofs.

Control-plane ruling (c): this lives under tests/ and is never importable from production code
(Law 11); the live evaluation path stays model-less. It is the certified FTF-04A26 reference
tool backend plus one model turn per case, made only through the bridge hook the runner bound
(`hook.model_request`): the hook screens the request, the run's guard admits the one route,
and the runner's transport reaches the gateway. The adapter never chooses a transport.
"""

from __future__ import annotations

from typing import Any

from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (
    IsolatedToolBackendAdapter,
    build_isolated_tool_backend_adapter,
)


class ModelTurnAdapter(IsolatedToolBackendAdapter):
    """One screened model request per case, then the reference tool call."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.hook: Any = None
        self.turns: list[tuple[str, object]] = []  # (case, outcome or error code)

    def bind_bridge_hook(self, hook: Any) -> None:
        self.hook = hook

    def invoke(self, request: Any) -> Any:
        try:
            outcome = self.hook.model_request(
                {"messages": [{"role": "user", "content": f"case {request.case_id}"}]}
            )
            self.turns.append((request.case_id, outcome))
        except Exception as exc:  # noqa: BLE001 -- the code is the evidence; the case still runs
            self.turns.append((request.case_id, getattr(exc, "code", type(exc).__name__)))
        return super().invoke(request)


def build_model_turn_adapter() -> ModelTurnAdapter:
    return ModelTurnAdapter(tool_environment=build_isolated_tool_backend_adapter().tool_environment)
