"""FTF-H027-P4c-B2 -- a transport that exists only where no private boundary is enforced.

Some outbound calls have no boundary surface to be routed on (today: the health check of a
component binding whose kind has none -- vLLM). Control-plane ruling (2026-12-02): such a call
is not a leak if, under an enforced boundary, it is refused before any socket. This module is
the one helper that makes that provable:

  `unless_boundary_enforced(refused)` returns the FTF-H006 `guarded_fetch` only when no private
  boundary is configured. When a boundary is enforced -- or is configured and does not load --
  it raises `refused()` instead (recorded as a boundary refusal event on `unknown`) and no
  transport is ever handed back.

The data-flow map (FTF-1804) classifies a call site whose only transport is this helper as
"refused under an enforced boundary" -- never a path out of a private deployment.
"""

from __future__ import annotations

from collections.abc import Callable

from packages.security import privacy_boundary as pb
from packages.security.outbound_guard import GuardedResponse, guarded_fetch

__all__ = ["unless_boundary_enforced"]

GuardedFetchFn = Callable[..., GuardedResponse]


def unless_boundary_enforced(refused: Callable[[], Exception]) -> GuardedFetchFn:
    """The FTF-H006 guard when no private boundary is configured; otherwise `refused()` is
    raised (and recorded) before any transport exists."""
    try:
        enforced = pb.runtime_private_boundary() is not None
    except pb.PrivacyBoundaryError:
        enforced = True  # configured but not loadable: enforcement that refuses
    if enforced:
        refusal = refused()
        pb._record_refusal("unknown", refusal)
        raise refusal
    return guarded_fetch
