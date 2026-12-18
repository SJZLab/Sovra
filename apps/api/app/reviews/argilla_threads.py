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
  visible, never hung) with `Retry-After: ARGILLA_RETRY_AFTER_S`.

FTF-LOOP2N-1-F5: the eight slots are shared fairly.

* one organization holds at most `ARGILLA_ORG_LIMIT` of them, so the rest stay open to others;
* the bulk admin handlers (queue create, export create, reconcile, reviewer sync: each makes an
  Argilla call per item or per member) hold at most `ARGILLA_BULK_LIMIT`, so the interactive ones
  (item read, respond) always have the rest;
* one organization's bulk calls hold at most `ARGILLA_ORG_BULK_LIMIT` of those, so another
  organization always has a bulk slot.

Every limiter is taken in ONE fixed order -- the organization's bulk limiter, the bulk limiter, the
organization's limiter, the gate -- all under the single `ARGILLA_CAPACITY_WAIT_S` deadline, and
each one taken is released whatever happens. A per-organization limiter lives only while some
request of that organization holds or waits on it.

`_GATE` is the bound that waits with a deadline; `_THREADS` is the limiter the thread call runs
under (only a holder of a `_GATE` token reaches it, so it never blocks).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Final, TypeVar

import anyio
from anyio import to_thread
from fastapi import HTTPException

__all__ = [
    "ARGILLA_BULK_LIMIT",
    "ARGILLA_CAPACITY_WAIT_S",
    "ARGILLA_ORG_BULK_LIMIT",
    "ARGILLA_ORG_LIMIT",
    "ARGILLA_RETRY_AFTER_S",
    "ARGILLA_THREAD_LIMIT",
    "run_argilla_off_loop",
]

ARGILLA_THREAD_LIMIT: Final = 8
ARGILLA_ORG_LIMIT: Final = 4
ARGILLA_BULK_LIMIT: Final = 3
ARGILLA_ORG_BULK_LIMIT: Final = 2
ARGILLA_CAPACITY_WAIT_S: Final = 30.0
ARGILLA_RETRY_AFTER_S: Final = 5

_GATE = anyio.CapacityLimiter(ARGILLA_THREAD_LIMIT)
_THREADS = anyio.CapacityLimiter(ARGILLA_THREAD_LIMIT)
_BULK = anyio.CapacityLimiter(ARGILLA_BULK_LIMIT)


@dataclass
class _Shared:
    """One organization's limiter and the requests holding or waiting on it."""

    limiter: anyio.CapacityLimiter
    users: int = field(default=0)


_ORG: dict[uuid.UUID, _Shared] = {}
_ORG_BULK: dict[uuid.UUID, _Shared] = {}

_T = TypeVar("_T")


def _join(table: dict[uuid.UUID, _Shared], org: uuid.UUID, total: int) -> anyio.CapacityLimiter:
    shared = table.get(org)
    if shared is None:
        shared = table[org] = _Shared(anyio.CapacityLimiter(total))
    shared.users += 1
    return shared.limiter


def _leave(table: dict[uuid.UUID, _Shared], org: uuid.UUID) -> None:
    shared = table[org]
    shared.users -= 1
    if shared.users == 0:
        del table[org]


async def run_argilla_off_loop(
    function: Callable[..., _T], *args: object, org: uuid.UUID, bulk: bool = False
) -> _T:
    """`function(*args)` on one of the Argilla handlers' own threads, as organization `org`
    (`bulk` for the per-item admin handlers); a typed 503 `argilla_capacity_exhausted` with
    `Retry-After` when no fair slot frees up within `ARGILLA_CAPACITY_WAIT_S`."""
    async with AsyncExitStack() as held:
        order: list[anyio.CapacityLimiter] = []
        if bulk:
            order.append(_join(_ORG_BULK, org, ARGILLA_ORG_BULK_LIMIT))
            held.callback(_leave, _ORG_BULK, org)
            order.append(_BULK)
        order.append(_join(_ORG, org, ARGILLA_ORG_LIMIT))
        held.callback(_leave, _ORG, org)
        order.append(_GATE)
        try:
            with anyio.fail_after(ARGILLA_CAPACITY_WAIT_S):
                for limiter in order:
                    await limiter.acquire()
                    held.callback(limiter.release)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=503,
                detail="argilla_capacity_exhausted",
                headers={"Retry-After": str(ARGILLA_RETRY_AFTER_S)},
            ) from exc
        result = await to_thread.run_sync(function, *args, limiter=_THREADS)
    return result
