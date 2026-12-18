"""FTF-LOOP1B3: the GitHub handlers' own worker threads.

The four GitHub handlers (branches, ref resolution, repository listing, source-snapshot capture)
run their blocking work off the event loop. A slow or silent GitHub holds that worker until the
GitHub client gives up (30 s per read, a 60 s header deadline and a body budget per request: 120 s
per GitHub GET; a capture makes up to four). On anyio's shared default limiter (40 workers, used by
every off-loop handler), 40 such requests would leave no worker for anything else, so these four
get their own bounded set:

* `GITHUB_THREAD_LIMIT` GitHub requests run at once, on their own threads, never on the shared
  default limiter's tokens;
* a request past the bound waits ON THE LOOP (holding no thread) for at most
  `GITHUB_CAPACITY_WAIT_S`, then answers a typed 503 `github_capacity_exhausted` (Law 17: visible,
  never hung) with `Retry-After: GITHUB_RETRY_AFTER_S` (FTF-LOOP1B3-F1).

`_GATE` is the bound that waits with a deadline; `_THREADS` is the limiter the thread call runs
under (only a holder of a `_GATE` token reaches it, so it never blocks).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, TypeVar

import anyio
from anyio import to_thread
from fastapi import HTTPException

__all__ = [
    "GITHUB_CAPACITY_WAIT_S",
    "GITHUB_RETRY_AFTER_S",
    "GITHUB_THREAD_LIMIT",
    "run_github_off_loop",
]

GITHUB_THREAD_LIMIT: Final = 8
GITHUB_CAPACITY_WAIT_S: Final = 30.0
# FTF-LOOP1B3-F1: the gate's 503 says when to try again (05-interface F5 uses the same 5 s).
GITHUB_RETRY_AFTER_S: Final = 5

_GATE = anyio.CapacityLimiter(GITHUB_THREAD_LIMIT)
_THREADS = anyio.CapacityLimiter(GITHUB_THREAD_LIMIT)

_T = TypeVar("_T")


async def run_github_off_loop(function: Callable[..., _T], *args: object) -> _T:
    """`function(*args)` on one of the GitHub handlers' own threads; a typed 503
    `github_capacity_exhausted` when none frees up within `GITHUB_CAPACITY_WAIT_S`."""
    try:
        with anyio.fail_after(GITHUB_CAPACITY_WAIT_S):
            await _GATE.acquire()
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail="github_capacity_exhausted",
            headers={"Retry-After": str(GITHUB_RETRY_AFTER_S)},
        ) from exc
    try:
        return await to_thread.run_sync(function, *args, limiter=_THREADS)
    finally:
        _GATE.release()
