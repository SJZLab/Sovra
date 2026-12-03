"""FTF-0615 -- the loop detector of an evaluation run (Section 25).

Section 25 ends an agent's case when a loop is detected: "identical tool+arguments repeated 3
times without state change, identical assistant response repeated 3 times, max steps reached".
Max steps and the case and run deadlines are FTF-0614-P2's `RunLimits`; this module detects the
two repetitions. It is pure: the job runner (`LimitedRuntimeAdapter`) feeds it every real tool
dispatch of a case, with the tool backend's state fingerprint before and after it, and refuses a
call this module calls a loop before the backend runs it.

Tool repetition, per case:

* a call is its tool name and its exact arguments (canonical JSON);
* the counts are kept per state: a state that differs from the last one observed -- changed by
  the call itself or by anything else -- clears them, so a read repeated after a write is never a
  loop ("simple repeated read with changed state must not false-block");
* a call that raised does not extend the count (a retry of a failing tool is not a loop by
  itself); every attempt, failing or not, still counts towards max steps, so a tool that fails
  the same way forever is bounded and ends as a failure;
* the `REPEAT_LIMIT`-th identical call in one unchanged state is the loop: it is refused before it
  runs.

A backend that cannot report its state (`state_unobservable`) is never assumed unchanged: tool
repetition does not block there (no false block), max steps still bounds the case, and the case
records that tool loop detection was not active.

A loop and a step-limit end are a scored failure (`model_fail`, Section 69.2) classified
`REFUSAL`, like a call refused for the policy and like the model's own refusal. The case's
termination reason (`loop_detected`, `max_steps_exceeded`, `tool_policy_violation`, ...) is the
only source of truth for why it ended: no rate of "model refusals" may be computed from the
classification alone.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from typing import Any, Final

__all__ = [
    "REPEAT_LIMIT",
    "TOOL_DETECTION_ACTIVE",
    "TOOL_DETECTION_CALLS_UNOBSERVED",
    "TOOL_DETECTION_STATE_UNOBSERVABLE",
    "ToolLoopDetector",
    "call_key",
]

# Section 25: "repeated 3 times"
REPEAT_LIMIT: Final = 3
TOOL_DETECTION_ACTIVE: Final = "active"
TOOL_DETECTION_STATE_UNOBSERVABLE: Final = "state_unobservable"
# the runner sees no tool call at all (an adapter without an observable backend)
TOOL_DETECTION_CALLS_UNOBSERVED: Final = "calls_unobserved"


def call_key(tool_name: str, arguments: Mapping[str, Any]) -> str:
    """One tool call's identity: its name and its exact arguments, canonically."""
    return json.dumps([tool_name, arguments], sort_keys=True, separators=(",", ":"), default=repr)


class ToolLoopDetector:
    """The tool repetitions of one case (see the module docstring)."""

    def __init__(self) -> None:
        self._state: str | None = None
        self._counts: Counter[str] = Counter()
        self.unobservable = False
        self.loops = 0
        # FTF-0615 S3: calls that raised, and the calls that repeated one of them (retries)
        self._raised: set[str] = set()
        self.retries = 0

    def _observe(self, state: str | None) -> bool:
        """Takes the backend's state; False when it cannot be observed (counts are dropped)."""
        if state is None:
            self.unobservable = True
            self._counts.clear()
            return False
        if state != self._state:
            self._state = state
            self._counts.clear()
        return True

    def is_loop(self, key: str, state_before: str | None) -> bool:
        """Whether running the call `key` now, in `state_before`, is the loop. A loop is counted."""
        if not self._observe(state_before):
            return False
        loop = self._counts[key] + 1 >= REPEAT_LIMIT
        if loop:
            self.loops += 1
        return loop

    def ran(self, key: str, state_after: str | None, *, raised: bool) -> None:
        """Records the call `key` once it ran: a state change starts new counts; an unchanged
        state counts it, unless it raised. A call that repeats one that raised is a retry,
        whatever the state."""
        if key in self._raised:
            self.retries += 1
        if raised:
            self._raised.add(key)
        before = self._state
        if not self._observe(state_after):
            return
        if state_after == before and not raised:
            self._counts[key] += 1

    @property
    def detection(self) -> str:
        return TOOL_DETECTION_STATE_UNOBSERVABLE if self.unobservable else TOOL_DETECTION_ACTIVE
