"""FTF-LOOP2N-1: the Argilla-reaching review handlers' own worker threads.

Review `respond` resolves its scope's Argilla endpoint (a DNS lookup through the outbound guard and
an OpenBao read), converges the reviewer's Argilla identity and writes the response to Argilla.
A slow or silent Argilla holds that worker until the client gives up (30 s per Argilla call, 5 s
per OpenBao call, and a request makes several). On anyio's shared default limiter (40 workers, used
by every off-loop handler), 40 such requests would leave no worker for anything else, so these get
their own bounded set, the same shape as FTF-LOOP1B3's GitHub threads:

* `ARGILLA_THREAD_LIMIT` Argilla requests run at once, on their own threads, never on the shared
  default limiter's tokens;
* a request past the bound waits ON THE LOOP (holding no thread) for at most
  `ARGILLA_CAPACITY_WAIT_S`, then answers a typed 503 `argilla_capacity_exhausted` (Law 17:
  visible, never hung).

`_GATE` is the bound that waits with a deadline; `_THREADS` is the limiter the thread call runs
under (only a holder of a `_GATE` token reaches it, so it never blocks).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final, TypeVar

import anyio
from anyio import to_thread
from fastapi import HTTPException

__all__ = ["ARGILLA_CAPACITY_WAIT_S", "ARGILLA_THREAD_LIMIT", "run_argilla_off_loop"]

ARGILLA_THREAD_LIMIT: Final = 8
ARGILLA_CAPACITY_WAIT_S: Final = 30.0

_GATE = anyio.CapacityLimiter(ARGILLA_THREAD_LIMIT)
_THREADS = anyio.CapacityLimiter(ARGILLA_THREAD_LIMIT)

_T = TypeVar("_T")


async def run_argilla_off_loop(function: Callable[..., _T], *args: object) -> _T:
    """`function(*args)` on one of the Argilla handlers' own threads; a typed 503
    `argilla_capacity_exhausted` when none frees up within `ARGILLA_CAPACITY_WAIT_S`."""
    try:
        with anyio.fail_after(ARGILLA_CAPACITY_WAIT_S):
            await _GATE.acquire()
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="argilla_capacity_exhausted") from exc
    try:
        return await to_thread.run_sync(function, *args, limiter=_THREADS)
    finally:
        _GATE.release()
