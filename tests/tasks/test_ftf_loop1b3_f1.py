#!/usr/bin/env python3
"""FTF-LOOP1B3-F1 -- the GitHub handlers' gate code in the contract, its 503 says when to retry.

M  `x-github-target-error-status` (packages/contracts/openapi/04A-interface.yaml) equals the codes
   the GitHub handlers' gate (apps/api/app/target_connectors/github_threads.py) raises, with their
   statuses -- both ways: a code in either place and not the other is RED.
C  the contract declares the four gated routes (FTF-04A03 listing, FTF-04A04 branches and ref
   resolve, FTF-04A05 source snapshot) at exactly the routers' own paths, each a POST whose 503 is
   the shared `GitHubHandlersBusy` response; that response declares `Retry-After` as a formal
   `headers:` object (an integer) and names `github_capacity_exhausted`.
H  the gate's 503 carries `Retry-After: GITHUB_RETRY_AFTER_S` (5).

No database required. Run: python3 tests/tasks/test_ftf_loop1b3_f1.py
"""

from __future__ import annotations

import ast
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import anyio  # noqa: E402
import yaml  # noqa: E402
from fastapi import HTTPException  # noqa: E402

import app.target_connectors.github_threads as _gt  # noqa: E402

CID = "FTF-LOOP1B3-F1"
FAILURES: list[str] = []
gt: Any = _gt
CONTRACT = ROOT / "packages/contracts/openapi/04A-interface.yaml"
THREADS = ROOT / "apps/api/app/target_connectors/github_threads.py"
ROUTES = {
    "github_repository_listing_routes": "_PATH",
    "github_branch_ref_routes": ("_BRANCHES_PATH", "_RESOLVE_REF_PATH"),
    "github_source_snapshot_routes": "_PATH",
}


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


def raised_codes(source: str) -> dict[str, int]:
    """Every `HTTPException(status_code=<int>, detail="<code>")` the module raises."""
    out: dict[str, int] = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "HTTPException":
            kw = {k.arg: k.value for k in node.keywords}
            status, detail = kw.get("status_code"), kw.get("detail")
            if isinstance(status, ast.Constant) and isinstance(detail, ast.Constant):
                out[str(detail.value)] = int(status.value)
    return out


def part_m(contract: dict[str, Any]) -> None:
    declared = dict(contract.get("x-github-target-error-status") or {})
    raised = raised_codes(THREADS.read_text())
    check(
        "M",
        f"the gate raises {raised}; the contract declares {declared}",
        raised == declared and raised == {"github_capacity_exhausted": 503},
    )


def part_c(contract: dict[str, Any]) -> None:
    import importlib

    paths = contract.get("paths") or {}
    router_paths: list[str] = []
    for module, names in ROUTES.items():
        mod = importlib.import_module(f"app.target_connectors.{module}")
        for name in (names,) if isinstance(names, str) else names:
            router_paths.append(getattr(mod, name))
    responses = (contract.get("components") or {}).get("responses") or {}
    busy = responses.get("GitHubHandlersBusy") or {}
    for path in router_paths:
        operation = (paths.get(path) or {}).get("post") or {}
        ops = set(paths.get(path) or {}) - {"parameters"}
        check(
            "C",
            f"{path.rsplit('/', 1)[-1]}: declared as a POST only ({sorted(ops)}), its 503 is the "
            f"shared busy response ({(operation.get('responses') or {}).get('503')})",
            ops == {"post"}
            and (operation.get("responses") or {}).get("503")
            == {"$ref": "#/components/responses/GitHubHandlersBusy"},
        )
    header = (busy.get("headers") or {}).get("Retry-After") or {}
    enum = (
        ((busy.get("content") or {}).get("application/json") or {})
        .get("schema", {})
        .get("properties", {})
        .get("detail", {})
        .get("enum", [])
    )
    check(
        "C",
        f"the busy response declares Retry-After as a header ({header}) and names the code "
        f"({enum})",
        (header.get("schema") or {}).get("type") == "integer"
        and "github_capacity_exhausted" in enum,
    )


def part_h() -> None:
    release = threading.Event()
    started = threading.Semaphore(0)
    seen: dict[str, Any] = {}

    def held() -> None:
        started.release()
        release.wait(10)

    async def scenario() -> None:
        async def hold() -> None:
            await gt.run_github_off_loop(held)

        async with anyio.create_task_group() as tg:
            for _ in range(gt.GITHUB_THREAD_LIMIT):
                tg.start_soon(hold)
            for _ in range(gt.GITHUB_THREAD_LIMIT):
                await anyio.to_thread.run_sync(
                    lambda: started.acquire(timeout=10), limiter=anyio.CapacityLimiter(1)
                )
            try:
                await gt.run_github_off_loop(lambda: None)
                seen["extra"] = "served"
            except HTTPException as exc:
                seen["extra"] = (exc.status_code, exc.detail, exc.headers)
            release.set()

    saved = gt.GITHUB_CAPACITY_WAIT_S
    gt.GITHUB_CAPACITY_WAIT_S = 0.3
    try:
        anyio.run(scenario)
    finally:
        gt.GITHUB_CAPACITY_WAIT_S = saved
    check(
        "H",
        f"the gate's 503 when every thread is busy: {seen.get('extra')}",
        seen.get("extra") == (503, "github_capacity_exhausted", {"Retry-After": "5"})
        and gt.GITHUB_RETRY_AFTER_S == 5,
    )


def main() -> int:
    contract = yaml.safe_load(CONTRACT.read_text())
    part_m(contract)
    part_c(contract)
    part_h()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
