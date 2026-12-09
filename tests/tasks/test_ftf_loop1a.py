"""FTF-LOOP1A task proof (no database): ten network-reaching route handlers off the event loop.

The API serves every request from one uvicorn process with one event loop. Ten route handlers
were `async def` and awaited nothing, yet called the network synchronously -- the secret manager,
the LiteLLM gateway, the object store, a component's health endpoint, Argilla -- ON the loop, so
one slow or silent peer stalled every request in the process (docs/implementation/
async-handler-inventory.md, class `no_await_net`). They are now plain `def`: FastAPI runs them in
its threadpool. Their bodies are unchanged.

S  tests/security/async_handler_check.py on the real app: 150 routes, 131 async handlers, none
   `no_await_net`; the ten are pinned in `DEF_HANDLERS` (served, plain `def`). On demo apps a
   pinned handler made `async def` again, or no longer served, is refused; the handler list
   holds no `no_await_net` entry.

The behaviour on a real server and PostgreSQL, one handler per peer kind with the peer held at
the transport boundary, is tests/integration/test_ftf_loop1a_off_loop.py.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import async_handler_check as ahc  # noqa: E402
from fastapi import FastAPI  # noqa: E402

CID = "FTF-LOOP1A"
FAILURES: list[str] = []


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"{part}: {label}")


def part_s() -> None:
    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    pinned = ahc.def_handler_violations(real)
    counts = {c: sum(v == c for v in ahc.ASYNC_HANDLERS.values()) for c in sorted(ahc.CLASSES)}
    check(
        "S",
        f"the real app: {walked} routes, {len(ahc.ASYNC_HANDLERS)} async handlers {counts}, every "
        f"one listed with its class {problems[:3]}",
        walked == 150 and problems == [] and len(ahc.ASYNC_HANDLERS) == 131,
    )
    check(
        "S",
        "no handler is listed as reaching the network on the loop (no_await_net)",
        counts["no_await_net"] == 0,
    )
    check(
        "S",
        f"the ten are served and plain def {pinned}",
        len(ahc.DEF_HANDLERS) == 10 and pinned == [],
    )
    served = {
        (ahc._module_of(r.endpoint), r.endpoint.__name__): r.endpoint for r in ahc.routes_of(real)
    }
    kinds = {
        key: inspect.iscoroutinefunction(served[key]) for key in ahc.DEF_HANDLERS if key in served
    }
    check(
        "S",
        f"each of the ten runs in the threadpool ({sum(not v for v in kinds.values())} of 10 def)",
        len(kinds) == 10 and not any(kinds.values()),
    )
    check(
        "S",
        "none of the ten is in the async list any more",
        not (set(ahc.ASYNC_HANDLERS) & ahc.DEF_HANDLERS),
    )

    demo = FastAPI()

    @demo.get("/again")
    async def again() -> dict[str, Any]:
        return {}

    @demo.get("/fine")
    def fine() -> dict[str, Any]:
        return {}

    here = ahc._module_of(again)
    pin = frozenset({(here, "again"), (here, "fine"), (here, "gone")})
    found = ahc.def_handler_violations(demo, pin)
    check(
        "S",
        f"a pinned handler async again, or no longer served, is refused ({found})",
        found
        == [
            f"{here}: `again` is `async def` again -- it reaches the network; keep `def`",
            f"{here}: `gone` is pinned as a plain def but is not served",
        ],
    )


def main() -> int:
    part_s()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
