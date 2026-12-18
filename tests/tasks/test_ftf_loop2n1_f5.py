#!/usr/bin/env python3
"""FTF-LOOP2N-1-F5 -- the Argilla gate's eight slots shared fairly, and its 503 says when to retry.

O  one organization holds at most ARGILLA_ORG_LIMIT (4) slots: its fifth call answers 503
   `argilla_capacity_exhausted` at the wait while another organization's call is served.
B  bulk calls hold at most ARGILLA_BULK_LIMIT (3) slots, one organization's bulk calls at most
   ARGILLA_ORG_BULK_LIMIT (2): an organization's third bulk call is refused while another
   organization's bulk call is served; with the three bulk slots held, a further bulk call is
   refused while an interactive call is served. The limiters are taken in one fixed order (the
   organization's bulk limiter, the bulk limiter, the organization's limiter, the gate): a bulk
   call waiting on the gate already holds its bulk tokens.
D  one deadline for every limiter: bulk tokens freed partway through the wait, the gate full, and
   the refusal still comes within ARGILLA_CAPACITY_WAIT_S.
L  every token is released on every path (served, refused at the wait, an error inside), and the
   per-organization limiters exist only while used.
H  the 503 carries `Retry-After: ARGILLA_RETRY_AFTER_S` (5).
S  the six review handlers pass their organization, and exactly the four bulk ones (create_queue,
   create_export, reconcile, sync_reviewers) pass `bulk=True`.

No database required. Run: python3 tests/tasks/test_ftf_loop2n1_f5.py
"""

from __future__ import annotations

import ast
import asyncio
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import anyio  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import app.reviews.argilla_threads as _at  # noqa: E402

CID = "FTF-LOOP2N-1-F5"
FAILURES: list[str] = []
at: Any = _at
WAIT_S = 0.4
A, B, C, D = (uuid.UUID(int=n) for n in (1, 2, 3, 4))


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _tokens() -> dict[str, Any]:
    return {
        "gate": at._GATE.borrowed_tokens,
        "bulk": at._BULK.borrowed_tokens,
        "orgs": sorted(str(k)[-1] for k in at._ORG),
        "org_bulk": sorted(str(k)[-1] for k in at._ORG_BULK),
    }


async def _scenario(
    holders: list[tuple[uuid.UUID, bool]], probes: list[tuple[uuid.UUID, bool]]
) -> dict[str, Any]:
    """Start `holders` (each held on its thread until released), then run each probe in turn:
    'served' when it ran, or the refusal's (status, detail, headers)."""
    release = threading.Event()
    started = threading.Semaphore(0)

    def held() -> str:
        started.release()
        release.wait(10)
        return "done"

    out: dict[str, Any] = {"probes": []}
    async with anyio.create_task_group() as tg:

        async def hold(org: uuid.UUID, bulk: bool) -> None:
            try:
                await at.run_argilla_off_loop(held, org=org, bulk=bulk)
            except HTTPException as exc:  # a holder refused (a leak): recorded, never a hang
                out.setdefault("holders_refused", []).append(exc.detail)
                started.release()

        for org, bulk in holders:
            tg.start_soon(hold, org, bulk)
        for _ in holders:
            await anyio.to_thread.run_sync(
                lambda: started.acquire(timeout=10), limiter=anyio.CapacityLimiter(1)
            )
        out["while_held"] = _tokens()
        for org, bulk in probes:
            try:
                got = await at.run_argilla_off_loop(lambda: "served", org=org, bulk=bulk)
            except HTTPException as exc:
                got = (exc.status_code, exc.detail, exc.headers)
            out["probes"].append(got)
        release.set()
    out["after"] = _tokens()
    return out


REFUSED = (503, "argilla_capacity_exhausted", {"Retry-After": "5"})


def main() -> int:
    saved = at.ARGILLA_CAPACITY_WAIT_S
    at.ARGILLA_CAPACITY_WAIT_S = WAIT_S
    clean = {"gate": 0, "bulk": 0, "orgs": [], "org_bulk": []}
    try:
        check(
            "O",
            f"the limits: org {at.ARGILLA_ORG_LIMIT}, bulk {at.ARGILLA_BULK_LIMIT}, org bulk "
            f"{at.ARGILLA_ORG_BULK_LIMIT}, Retry-After {at.ARGILLA_RETRY_AFTER_S}",
            (at.ARGILLA_THREAD_LIMIT, at.ARGILLA_ORG_LIMIT, at.ARGILLA_BULK_LIMIT) == (8, 4, 3)
            and at.ARGILLA_ORG_BULK_LIMIT == 2
            and at.ARGILLA_RETRY_AFTER_S == 5
            and at._BULK.total_tokens == 3,
        )
        got = asyncio.run(_scenario([(A, False)] * 4, [(A, False), (B, False)]))
        check(
            "O",
            f"org A holds 4: its 5th {got['probes'][0]}, org B {got['probes'][1]}; held "
            f"{got['while_held']}; after {got['after']}",
            got["probes"] == [REFUSED, "served"]
            and "holders_refused" not in got
            and got["while_held"]["gate"] == 4
            and got["after"] == clean,
        )
        got = asyncio.run(_scenario([(A, True)] * 2, [(A, True), (B, True), (A, False)]))
        check(
            "B",
            f"org A holds 2 bulk: its 3rd bulk {got['probes'][0]}, org B bulk "
            f"{got['probes'][1]}, org A interactive {got['probes'][2]}; held "
            f"{got['while_held']}; after {got['after']}",
            got["probes"] == [REFUSED, "served", "served"]
            and "holders_refused" not in got
            and got["while_held"]["bulk"] == 2
            and got["while_held"]["org_bulk"] == ["1"]
            and got["after"] == clean,
        )
        got = asyncio.run(_scenario([(A, True), (A, True), (B, True)], [(C, True), (C, False)]))
        check(
            "B",
            f"3 bulk slots held (A, A, B): org C bulk {got['probes'][0]}, org C interactive "
            f"{got['probes'][1]}; held {got['while_held']}; after {got['after']}",
            got["probes"] == [REFUSED, "served"]
            and "holders_refused" not in got
            and got["while_held"]["bulk"] == 3
            and got["after"] == clean,
        )

        async def order_probe() -> dict[str, Any]:
            release = threading.Event()
            started = threading.Semaphore(0)

            def held() -> None:
                started.release()
                release.wait(10)

            out: dict[str, Any] = {}
            async with anyio.create_task_group() as tg:

                async def hold(org: uuid.UUID) -> None:
                    try:
                        await at.run_argilla_off_loop(held, org=org)
                    except HTTPException as exc:
                        out.setdefault("holders_refused", []).append(exc.detail)
                        started.release()

                for n in range(8):
                    tg.start_soon(hold, uuid.UUID(int=10 + n % 2))
                for _ in range(8):
                    await anyio.to_thread.run_sync(
                        lambda: started.acquire(timeout=10), limiter=anyio.CapacityLimiter(1)
                    )

                async def waiting_bulk() -> None:
                    try:
                        await at.run_argilla_off_loop(lambda: None, org=D, bulk=True)
                        out["bulk"] = "served"
                    except HTTPException as exc:
                        out["bulk"] = (exc.status_code, exc.detail)

                tg.start_soon(waiting_bulk)
                await anyio.sleep(WAIT_S / 2)
                out["waiting"] = _tokens()
                await anyio.sleep(WAIT_S)
                out["refused"] = _tokens()
                release.set()
            out["after"] = _tokens()
            return out

        got = asyncio.run(order_probe())
        check(
            "B",
            f"a bulk call waiting on a full gate already holds its bulk and org-bulk tokens "
            f"{got['waiting']}; refused {got['bulk']} it holds none {got['refused']}",
            "holders_refused" not in got
            and got["waiting"]["bulk"] == 1
            and got["waiting"]["org_bulk"] == ["4"]
            and "4" in got["waiting"]["orgs"]
            and got["bulk"] == (503, "argilla_capacity_exhausted")
            and got["refused"]["bulk"] == 0
            and got["refused"]["org_bulk"] == []
            and "4" not in got["refused"]["orgs"]
            and got["after"] == clean,
        )

        async def deadline_and_order() -> dict[str, Any]:
            """D: the single deadline -- the bulk tokens free partway through the wait while the
            gate stays full, and the refusal still comes within ARGILLA_CAPACITY_WAIT_S of the
            start (a deadline per limiter would restart it at the gate).
            Q: the fixed order between the bulk and organization limiters -- a bulk call waiting on
            its organization's full cap already holds a bulk token; one waiting on the full bulk
            limiter holds no token of its organization's limiter."""
            out: dict[str, Any] = {}
            release = threading.Event()
            started = threading.Semaphore(0)

            def held() -> None:
                started.release()
                release.wait(10)

            async def hold(org: uuid.UUID) -> None:
                try:
                    await at.run_argilla_off_loop(held, org=org)
                except HTTPException:
                    out.setdefault("holders_refused", []).append(org)
                    started.release()

            async def probe(org: uuid.UUID, key: str) -> None:
                began = anyio.current_time()
                try:
                    await at.run_argilla_off_loop(lambda: None, org=org, bulk=True)
                    out[key] = ("served", anyio.current_time() - began)
                except HTTPException as exc:
                    out[key] = (exc.status_code, anyio.current_time() - began)

            async def wait_started(n: int) -> None:
                for _ in range(n):
                    await anyio.to_thread.run_sync(
                        lambda: started.acquire(timeout=10), limiter=anyio.CapacityLimiter(1)
                    )

            # D: three bulk tokens borrowed directly, the gate full with eight interactive calls.
            owners = [object() for _ in range(at.ARGILLA_BULK_LIMIT)]
            for owner in owners:
                at._BULK.acquire_on_behalf_of_nowait(owner)
            async with anyio.create_task_group() as tg:
                for n in range(at.ARGILLA_THREAD_LIMIT):
                    tg.start_soon(hold, uuid.UUID(int=20 + n % 2))
                await wait_started(at.ARGILLA_THREAD_LIMIT)
                tg.start_soon(probe, uuid.UUID(int=30), "deadline")
                await anyio.sleep(WAIT_S * 0.6)
                for owner in owners:
                    at._BULK.release_on_behalf_of(owner)
                await anyio.sleep(WAIT_S)
                release.set()
            release.clear()

            # Q1: org E's four interactive calls fill its cap; its bulk call waits there.
            async with anyio.create_task_group() as tg:
                org_e = uuid.UUID(int=40)
                for _ in range(at.ARGILLA_ORG_LIMIT):
                    tg.start_soon(hold, org_e)
                await wait_started(at.ARGILLA_ORG_LIMIT)
                tg.start_soon(probe, org_e, "own_cap")
                await anyio.sleep(WAIT_S / 2)
                out["own_cap_waiting"] = at._BULK.borrowed_tokens
                out["own_cap_gate"] = at._GATE.borrowed_tokens
                await anyio.sleep(WAIT_S)
                release.set()
            release.clear()

            # Q0: org G holds its two bulk calls; its third waits on G's own bulk cap holding no
            # global bulk token, so org H's bulk call, started meanwhile, is served at once.
            org_g, org_h = uuid.UUID(int=60), uuid.UUID(int=61)

            async def hold_bulk(org: uuid.UUID) -> None:
                try:
                    await at.run_argilla_off_loop(held, org=org, bulk=True)
                except HTTPException:
                    out.setdefault("holders_refused", []).append(org)
                    started.release()

            async with anyio.create_task_group() as tg:
                for _ in range(at.ARGILLA_ORG_BULK_LIMIT):
                    tg.start_soon(hold_bulk, org_g)
                await wait_started(at.ARGILLA_ORG_BULK_LIMIT)
                tg.start_soon(probe, org_g, "third_bulk")
                await anyio.sleep(WAIT_S / 4)
                out["third_waiting_bulk"] = at._BULK.borrowed_tokens
                tg.start_soon(probe, org_h, "other_bulk")
                await anyio.sleep(WAIT_S)
                release.set()
            release.clear()

            # Q2: the bulk limiter full; org F's bulk call waits there.
            owners = [object() for _ in range(at.ARGILLA_BULK_LIMIT)]
            for owner in owners:
                at._BULK.acquire_on_behalf_of_nowait(owner)
            org_f = uuid.UUID(int=50)
            async with anyio.create_task_group() as tg:
                tg.start_soon(probe, org_f, "bulk_full")
                await anyio.sleep(WAIT_S / 2)
                shared = at._ORG.get(org_f)
                out["bulk_full_org_tokens"] = (
                    None if shared is None else shared.limiter.borrowed_tokens
                )
            for owner in owners:
                at._BULK.release_on_behalf_of(owner)
            out["after"] = _tokens()
            return out

        dq = asyncio.run(deadline_and_order())
        check(
            "D",
            f"bulk tokens freed at {WAIT_S * 0.6:.2f}s with the gate full: the bulk call is "
            f"refused {dq.get('deadline')} (wait {WAIT_S}s, one deadline)",
            isinstance(dq.get("deadline"), tuple)
            and dq["deadline"][0] == 503
            and dq["deadline"][1] < WAIT_S + 0.15
            and "holders_refused" not in dq,
        )
        check(
            "B",
            f"a bulk call waiting on its organization's full cap holds a bulk token "
            f"({dq.get('own_cap_waiting')} borrowed), refused {dq.get('own_cap')}; one waiting on "
            f"the full bulk limiter holds {dq.get('bulk_full_org_tokens')} of its organization's "
            f"tokens, refused {dq.get('bulk_full')}; after {dq.get('after')}",
            dq.get("own_cap_waiting") == 1
            and dq.get("own_cap_gate") == at.ARGILLA_ORG_LIMIT
            and dq.get("own_cap", (None,))[0] == 503
            and dq.get("bulk_full_org_tokens") == 0
            and dq.get("bulk_full", (None,))[0] == 503
            and dq.get("after") == clean,
        )

        third, other = dq.get("third_bulk", (None, 0.0)), dq.get("other_bulk", (None, 0.0))
        check(
            "B",
            f"org G's third bulk call waits on G's own bulk cap holding no global bulk token "
            f"({dq.get('third_waiting_bulk')} borrowed) and is refused {third}; org H's bulk call "
            f"started meanwhile is {other}",
            dq.get("third_waiting_bulk") == at.ARGILLA_ORG_BULK_LIMIT
            and third[0] == 503
            and other[0] == "served"
            and other[1] < WAIT_S / 4,
        )

        async def errors() -> dict[bool, Any]:
            def boom() -> None:
                raise RuntimeError("inside")

            out: dict[bool, Any] = {}
            for bulk in (False, True):
                try:
                    await at.run_argilla_off_loop(boom, org=A, bulk=bulk)
                    out[bulk] = "returned"
                except RuntimeError:
                    out[bulk] = _tokens()
            return out

        errs = asyncio.run(errors())
        check(
            "L",
            f"an error inside releases every token: {errs}",
            errs == {False: clean, True: clean},
        )

        async def kept_alive(bulk: bool) -> dict[str, Any]:
            """One long call of org A keeps its limiters alive; sequential calls before it must
            give their tokens back, so the full share is still free to concurrent calls."""
            release_long = threading.Event()
            long_started = threading.Event()
            share = at.ARGILLA_ORG_BULK_LIMIT if bulk else at.ARGILLA_ORG_LIMIT

            def long() -> None:
                long_started.set()
                release_long.wait(10)

            out: dict[str, Any] = {}
            async with anyio.create_task_group() as tg:

                async def hold_long() -> None:
                    try:
                        await at.run_argilla_off_loop(long, org=A, bulk=bulk)
                    except HTTPException:
                        out["long_refused"] = True
                        long_started.set()

                tg.start_soon(hold_long)
                await anyio.to_thread.run_sync(
                    lambda: long_started.wait(10), limiter=anyio.CapacityLimiter(1)
                )
                for _ in range(3):
                    await at.run_argilla_off_loop(lambda: None, org=A, bulk=bulk)
                refused = 0
                for _ in range(share - 1):
                    try:
                        await at.run_argilla_off_loop(lambda: None, org=A, bulk=bulk)
                    except HTTPException:
                        refused += 1
                out["refused"] = refused
                release_long.set()
            out["after"] = _tokens()
            return out

        for bulk in (False, True):
            kept = asyncio.run(kept_alive(bulk))
            check(
                "L",
                f"bulk={bulk}: after sequential calls of org A beside a long one, the rest of its "
                f"share is free ({kept['refused']} refused); after {kept['after']}",
                kept["refused"] == 0 and "long_refused" not in kept and kept["after"] == clean,
            )
    finally:
        at.ARGILLA_CAPACITY_WAIT_S = saved
    part_s()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


def part_s() -> None:
    expect = {
        ("review_queue_routes.py", "create_queue"): True,
        ("review_queue_routes.py", "list_items"): False,
        ("review_queue_routes.py", "respond"): False,
        ("review_queue_routes.py", "reconcile"): True,
        ("review_queue_routes.py", "sync_reviewers"): True,
        ("review_export_routes.py", "create_export"): True,
    }
    for (module, handler), bulk in expect.items():
        tree = ast.parse((ROOT / "apps/api/app/reviews" / module).read_text())
        fn = next(
            (
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == handler
            ),
            None,
        )
        calls = [
            n
            for n in (ast.walk(fn) if fn is not None else [])
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "run_argilla_off_loop"
        ]
        keywords = {k.arg: ast.unparse(k.value) for c in calls for k in c.keywords}
        check(
            "S",
            f"{handler} gates as its organization, bulk={bulk}: {keywords}",
            len(calls) == 1
            and keywords.get("org") == "ctx.organization_id"
            and (keywords.get("bulk") == "True") == bulk
            and (bulk or "bulk" not in keywords),
        )


if __name__ == "__main__":
    sys.exit(main())
