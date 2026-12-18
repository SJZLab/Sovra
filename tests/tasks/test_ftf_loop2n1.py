"""FTF-LOOP2N-1 task proof (no database): review `respond`, a network peer, off the event loop on
its own bounded Argilla threads; the handler check files a network peer on the loop as such.

Review `respond` awaited the request body and then, ON the one uvicorn loop, opened a database
session, resolved its scope's Argilla endpoint (a DNS lookup through the outbound guard and an
OpenBao read), converged the reviewer's Argilla identity and wrote the response to Argilla. It now
reads the body and type-checks it on the loop, then makes ONE call,
`await run_argilla_off_loop(_respond_off_loop, ...)`, whose function holds the rest of the old body
unchanged. `run_argilla_off_loop` (app/reviews/argilla_threads.py) runs it on the Argilla handlers'
own 8 threads, never on the shared default limiter; a request past the bound waits on the loop for
at most 30 s, then answers a typed 503 `argilla_capacity_exhausted`.

S  tests/security/async_handler_check.py on the real app: 151 routes, 134 async handlers (33
   `awaits_then_blocks`, 0 `awaits_then_net`, 70 `no_await_db`, 0 `no_await_net`, 31
   `truly_async`), no problem; `respond` is `truly_async`, awaits exactly one
   `run_argilla_off_loop`, whose first argument is the router's plain-`def` `_respond_off_loop`,
   makes no blocking call itself, and that function makes the network calls (scope endpoint,
   reviewer convergence, the Argilla response write).
N  the class split: an `async def` that awaits and then makes a `NET_CALLS` call (directly, or
   through a router-closure function it calls) is `awaits_then_net`, never `awaits_then_blocks`;
   database-only stays `awaits_then_blocks`; a handler listed `awaits_then_blocks` whose body
   reaches the network is a reported problem; the peer-hiding helpers are named in `NET_CALLS`.
K  the gate: 8 threads and a 30 s wait; with the bound of calls in flight one more waits on the
   loop and answers 503 `argilla_capacity_exhausted` once the wait ends (the wait shortened for
   the test); the calls run on the gate's own limiter and borrow no token of the shared default
   limiter; a released slot serves the next call; an error inside releases its slot.
R  `respond` keeps its contract after the move, through FastAPI's TestClient with its session,
   store, OpenBao and Argilla helpers replaced: 201 for a new response and 200 for a revision, on
   a gate thread; every typed outcome on the way (item not found, visibility refused, reviewer not
   authorized, an endpoint refusal, a tenant refusal, a refused convergence, the store's, Argilla's,
   OpenBao's and the identity store's errors) answers its code and status.

The behaviour on a real server and PostgreSQL, with Argilla held at the transport boundary, is
tests/integration/test_ftf_loop2n1_off_loop.py.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "security"))

import async_handler_check as ahc  # noqa: E402

CID = "FTF-LOOP2N-1"
FAILURES: list[str] = []
MODULE = "app/reviews/review_queue_routes.py"
# FTF-LOOP2N-1-F2: the endpoint is resolved (and the binding re-read) by resolve_for_write.
NETWORK = frozenset({"resolve_for_write", "_converge_reviewer", "submit_review_response"})


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _calls(fn: Any) -> tuple[list[ast.Call], set[str]]:
    """(the awaited calls, the names of the unawaited calls) of the function's own body."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    nodes = list(ahc._own(tree))
    awaited = [n.value for n in nodes if isinstance(n, ast.Await) and isinstance(n.value, ast.Call)]
    ids = {id(c) for c in awaited}
    called = {ast.unparse(n.func) for n in nodes if isinstance(n, ast.Call) and id(n) not in ids}
    return awaited, called


def part_s() -> None:
    real = ahc._real_app()
    walked, problems = ahc.violations(real)
    found = ahc.async_handlers(real)
    counts = {c: sum(1 for v in found.values() if v == c) for c in sorted(ahc.CLASSES)}
    check(
        "S",
        f"the real app: {walked} routes, {len(found)} async handlers {counts}, problems {problems}",
        walked == 151
        and problems == []
        and len(found) == len(ahc.ASYNC_HANDLERS) == 134
        and counts
        == {
            "awaits_then_blocks": 33,
            "awaits_then_net": 0,
            "no_await_db": 70,
            "no_await_net": 0,
            "truly_async": 31,
        },
    )
    endpoints = {
        (ahc._module_of(r.endpoint), r.endpoint.__name__): r.endpoint for r in ahc.routes_of(real)
    }
    fn = endpoints.get((MODULE, "respond"))
    if fn is None:
        check("S", "respond is served", False)
        return
    awaited, called = _calls(fn)
    offloads = [
        c
        for c in awaited
        if ast.unparse(c.func) == "run_argilla_off_loop"
        and c.args
        and isinstance(c.args[0], ast.Name)
    ]
    first = offloads[0].args[0] if len(offloads) == 1 else None
    target = (
        inspect.getclosurevars(fn).nonlocals.get(first.id) if isinstance(first, ast.Name) else None
    )
    target_calls = _calls(target)[1] if inspect.isfunction(target) else set()
    on_loop = sorted(called & (ahc.DB_CALLS | ahc.NET_CALLS | NETWORK))
    check(
        "S",
        f"respond is {ahc.classify(fn)} (listed {ahc.ASYNC_HANDLERS.get((MODULE, 'respond'))}), "
        f"awaits one run_argilla_off_loop({getattr(target, '__name__', target)}) of "
        f"{[ast.unparse(c.func) for c in awaited]}, blocks on the loop on {on_loop}; the off-loop "
        f"def makes {sorted(target_calls & NETWORK)}",
        ahc.classify(fn) == ahc.ASYNC_HANDLERS.get((MODULE, "respond")) == "truly_async"
        and len(offloads) == 1
        and len(awaited) == 2
        and inspect.isfunction(target)
        and not inspect.iscoroutinefunction(target)
        and target.__name__ == "_respond_off_loop"
        and on_loop == []
        and "_respond_off_loop" not in called
        and target_calls >= NETWORK
        and "tenant_scoped_session_for" in target_calls,
    )


def part_n() -> None:
    from fastapi import FastAPI, Request
    from fastapi.concurrency import run_in_threadpool

    def tenant_scoped_session_for() -> contextlib.nullcontext[None]:
        return contextlib.nullcontext()

    def submit_review_response() -> None:
        """A stand-in named like a peer-hiding helper (the classifier reads call names)."""

    def resolve_scope_endpoint() -> None:
        """Another stand-in."""

    def build() -> FastAPI:
        demo = FastAPI()

        def _peer_off_loop() -> None:
            submit_review_response()

        @demo.post("/net")
        async def net(request: Request) -> dict[str, Any]:
            await request.body()
            with tenant_scoped_session_for():
                submit_review_response()
            return {}

        @demo.post("/hidden")
        async def hidden(request: Request) -> dict[str, Any]:
            await request.body()
            _peer_off_loop()
            return {}

        @demo.post("/db")
        async def db(request: Request) -> dict[str, Any]:
            await request.body()
            with tenant_scoped_session_for():
                return {}

        @demo.post("/endpoint")
        async def endpoint(request: Request) -> dict[str, Any]:
            await request.body()
            resolve_scope_endpoint()
            return {}

        @demo.post("/moved")
        async def moved(request: Request) -> dict[str, Any]:
            await request.body()
            await run_in_threadpool(_peer_off_loop)
            return {}

        return demo

    demo = build()
    here = ahc._module_of(demo.routes[-1].endpoint)  # type: ignore[attr-defined]
    found = ahc.async_handlers(demo)
    want = {
        (here, "net"): "awaits_then_net",
        (here, "hidden"): "awaits_then_net",
        (here, "db"): "awaits_then_blocks",
        (here, "endpoint"): "awaits_then_net",
        (here, "moved"): "truly_async",
    }
    check(
        "N",
        f"classify: a peer after an await (direct, through a router-closure helper, a resolver) "
        f"is awaits_then_net; database only is awaits_then_blocks; moved is truly_async "
        f"({sorted(found.items())})",
        found == want,
    )
    listed = {**want, (here, "net"): "awaits_then_blocks"}
    _walked, problems = ahc.violations(demo, listed, expected_routes=None)
    check(
        "N",
        f"a network handler listed awaits_then_blocks is a reported problem: {problems}",
        len(problems) == 1
        and "`net` listed awaits_then_blocks, its body is awaits_then_net" in problems[0],
    )
    hidden_helpers = {
        "submit_review_response",
        "resolve_scope_endpoint",
        "resolve_org_endpoint",
        "ensure_reviewer_identity",
        "resolve_secret_ref",
        "store_secret_ref",
        "resolve_and_validate",
        "getaddrinfo",
        "socket.getaddrinfo",
        "scope_endpoint",
        "_converge_reviewer",
        "_owner_client",
    }
    check(
        "N",
        f"the peer-hiding helpers are NET_CALLS: missing {sorted(hidden_helpers - ahc.NET_CALLS)}",
        hidden_helpers <= ahc.NET_CALLS and not (hidden_helpers & ahc.DB_CALLS),
    )
    check(
        "N",
        f"awaits_then_net is a class ({sorted(ahc.CLASSES)})",
        "awaits_then_net" in ahc.CLASSES and len(ahc.CLASSES) == 5,
    )


def part_k() -> None:
    import anyio
    from anyio import to_thread
    from fastapi import HTTPException

    from app.reviews import argilla_threads as at

    check(
        "K",
        f"the Argilla gate: {at.ARGILLA_THREAD_LIMIT} threads, {at.ARGILLA_CAPACITY_WAIT_S} s wait",
        at.ARGILLA_THREAD_LIMIT == 8
        and at.ARGILLA_CAPACITY_WAIT_S == 30.0
        and at._GATE.total_tokens == 8
        and at._THREADS.total_tokens == 8
        and at._GATE is not at._THREADS,
    )

    async def scenario() -> dict[str, Any]:
        release = threading.Event()
        started = threading.Barrier(9, timeout=10)
        seen: dict[str, Any] = {"default": [], "threads": []}
        default_limiter = to_thread.current_default_thread_limiter()

        def held() -> str:
            seen["default"].append(default_limiter.borrowed_tokens)
            seen["threads"].append(at._THREADS.borrowed_tokens)
            started.wait()
            release.wait(10)
            return "done"

        saved = at.ARGILLA_CAPACITY_WAIT_S
        at.ARGILLA_CAPACITY_WAIT_S = 0.5  # type: ignore[misc]
        out: dict[str, Any] = {}
        try:
            async with anyio.create_task_group() as tg:
                results: list[object] = []

                # FTF-LOOP2N-1-F5: one organization holds at most 4 slots, so two fill the 8.
                async def run_one(org: Any) -> None:
                    results.append(await at.run_argilla_off_loop(held, org=org))

                for n in range(8):
                    tg.start_soon(run_one, uuid.UUID(int=1 + n % 2))
                await anyio.to_thread.run_sync(started.wait, limiter=anyio.CapacityLimiter(1))
                began = time.monotonic()
                try:
                    await at.run_argilla_off_loop(held, org=uuid.UUID(int=3))
                    out["ninth"] = "ran"
                except HTTPException as exc:
                    out["ninth"] = (exc.status_code, exc.detail)
                out["waited"] = time.monotonic() - began
                out["gate_borrowed"] = at._GATE.borrowed_tokens
                release.set()
            out["results"] = results
            out["after"] = at._GATE.borrowed_tokens
            try:
                with anyio.fail_after(2):
                    out["next"] = await at.run_argilla_off_loop(
                        lambda: "next", org=uuid.UUID(int=3)
                    )
            except (TimeoutError, HTTPException) as exc:
                out["next"] = f"not served ({type(exc).__name__})"

            def boom() -> None:
                raise RuntimeError("inside")

            try:
                with anyio.fail_after(2):
                    await at.run_argilla_off_loop(boom, org=uuid.UUID(int=3))
            except RuntimeError:
                out["boom"] = "raised"
            except (TimeoutError, HTTPException) as exc:
                out["boom"] = f"not served ({type(exc).__name__})"
            out["after_boom"] = at._GATE.borrowed_tokens
        finally:
            at.ARGILLA_CAPACITY_WAIT_S = saved  # type: ignore[misc]
        out["default"] = seen["default"]
        out["threads"] = seen["threads"]
        return out

    got = asyncio.run(scenario())
    check(
        "K",
        f"8 in flight, a 9th answers {got.get('ninth')} after {got.get('waited', 0):.2f}s (wait "
        f"0.5 s) with {got.get('gate_borrowed')} gate tokens held; the shared default limiter "
        f"lent {set(got.get('default', []))} tokens to the gate's calls, which ran on its own "
        f"limiter (peak {max(got.get('threads') or [0])}); after release {got.get('after')} held, "
        f"the next call {got.get('next')!r}; an error {got.get('boom')} and left "
        f"{got.get('after_boom')} held",
        got.get("ninth") == (503, "argilla_capacity_exhausted")
        and 0.45 <= got.get("waited", 0) < 3.0
        and got.get("gate_borrowed") == 8
        and set(got.get("default", [])) == {0}
        and max(got.get("threads") or [0]) >= 1
        and got.get("results") == ["done"] * 8
        and got.get("after") == 0
        and got.get("next") == "next"
        and got.get("boom") == "raised"
        and got.get("after_boom") == 0,
    )


def part_r() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from packages.integrations.argilla.client import ArgillaRejectedError, ArgillaUnavailableError
    from packages.litellm_client.secret_manager_integration import SecretManagerError

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.auth.tenant_isolation_query_guards import TenantContextError
    from app.datasets.dataset_mapping_store import MappingStoreError
    from app.reviews import argilla_identity_store as identities
    from app.reviews import argilla_threads as at
    from app.reviews import review_queue_routes as _qr
    from app.reviews.review_export_routes import OwnerApiError
    from app.reviews.review_queue_store import ReviewQueueError

    qr: Any = _qr
    org, project, queue_id, scope_id = (uuid.UUID(int=n) for n in (31, 32, 33, 34))
    state: dict[str, Any] = {}
    seen: dict[str, Any] = {}

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        if state.get("tenant"):
            raise TenantContextError("x")
        yield object()

    def visibility(*_a: Any, **_k: Any) -> tuple[bool, bool]:
        if state.get("visibility"):
            raise MappingStoreError("dataset_not_found")
        return True, state.get("reveal", True)

    def endpoint(*_a: Any, **_k: Any) -> Any:
        if state.get("endpoint"):
            raise OwnerApiError(state["endpoint"])
        return SimpleNamespace(transport=lambda key=None: ("transport", key))

    def converge(*_a: Any, **kwargs: Any) -> str | None:
        seen["converge"] = kwargs
        if state.get("converge_raise") is not None:
            raise state["converge_raise"]
        return state.get("refused")

    def submit(*_a: Any, **kwargs: Any) -> Any:
        seen["submit"] = kwargs
        seen["thread"] = threading.current_thread()
        seen["gate_threads"] = at._THREADS.borrowed_tokens
        if state.get("submit_raise") is not None:
            raise state["submit_raise"]
        return SimpleNamespace(
            id=uuid.UUID(int=40),
            queue_id=queue_id,
            item_id=uuid.UUID(int=41),
            decision=kwargs["decision"],
            rationale=kwargs["rationale"],
            response_sha256="ab" * 32,
            row_version=state.get("row_version", 1),
        )

    replaced = {
        "tenant_scoped_session_for": session_for,
        "_queue_row": lambda *_a, **_k: SimpleNamespace(
            id=queue_id, dataset_id=uuid.UUID(int=35), scope_id=scope_id
        ),
        "_item_exists": lambda *_a, **_k: state.get("exists", True),
        "dataset_visibility": visibility,
        # FTF-LOOP2N-1-F2: read in the session, resolved after it, re-read before writing.
        "read_scope_binding": lambda *_a, **_k: SimpleNamespace(scope_id=scope_id),
        "endpoint_of": endpoint,
        "require_binding_unchanged": lambda *_a: None,
        "_scope_record": lambda *_a, **_k: "scope-record",
        "_owner_client": lambda _e: "owner-client",
        "_converge_reviewer": converge,
        "submit_review_response": submit,
        "ArgillaReviewApi": lambda transport: ("api", transport),
    }
    saved = {name: getattr(qr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(qr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            qr.build_review_queue_router(
                lambda: None,
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "reviewer-1"),
                role_lookup=lambda *_: Role.ML_ENGINEER,
                openbao_factory=lambda: "openbao-config",
                storage_factory=lambda: None,
                argilla_policy_factory=lambda: None,
            )
        )
        client = TestClient(app, raise_server_exceptions=False)
        path = f"/api/v1/organizations/{org}/projects/{project}/reviews/{queue_id}/responses"
        body = {
            "record_id": "rec-1",
            "decision": "accept",
            "rationale": "fine",
            "expected_version": 3,
        }

        def post() -> Any:
            return client.post(path, json=body)

        answer = post()
        submitted = seen.get("submit", {})
        check(
            "R",
            f"a new response answers {answer.status_code} {answer.json()}, on a gate thread "
            f"({getattr(seen.get('thread'), 'name', None)}, {seen.get('gate_threads')} gate "
            f"token), the body, the principal and the OpenBao config passed through",
            answer.status_code == 201
            and answer.json()
            == {
                "id": str(uuid.UUID(int=40)),
                "queue_id": str(queue_id),
                "item_id": str(uuid.UUID(int=41)),
                "record_id": "rec-1",
                "decision": "accept",
                "rationale": "fine",
                "response_sha256": "ab" * 32,
                "row_version": 1,
            }
            and seen.get("gate_threads") == 1
            and submitted.get("record_id") == "rec-1"
            and submitted.get("decision") == "accept"
            and submitted.get("rationale") == "fine"
            and submitted.get("expected_version") == 3
            and submitted.get("issuer") == "https://i"
            and submitted.get("subject") == "reviewer-1"
            and submitted.get("queue_id") == queue_id
            and submitted.get("openbao_config") == "openbao-config"
            and submitted.get("owner_api") == ("api", ("transport", None))
            and submitted.get("reviewer_api_factory")("k") == ("api", ("transport", "k"))
            and seen.get("converge", {}).get("scope") == "scope-record"
            and seen.get("converge", {}).get("client") == "owner-client"
            and seen.get("converge", {}).get("subject") == "reviewer-1",
        )
        state["row_version"] = 2
        answer = post()
        check("R", f"a revision answers {answer.status_code}", answer.status_code == 200)
        state.clear()
        cases: list[tuple[str, dict[str, Any], int, str]] = [
            ("an item of another queue", {"exists": False}, 404, "review_item_not_found"),
            ("visibility refused", {"visibility": True}, 404, "not_found"),
            (
                "a reviewer who may only see masked text",
                {"reveal": False},
                403,
                "reviewer_not_authorized",
            ),
            (
                "an endpoint refusal",
                {"endpoint": "argilla_not_configured"},
                503,
                "argilla_not_configured",
            ),
            ("a tenant refusal", {"tenant": True}, 404, "not_found"),
            ("a refused convergence", {"refused": "reviewer_revoked"}, 403, "reviewer_revoked"),
            (
                "the store's error",
                {"submit_raise": ReviewQueueError("review_version_conflict")},
                409,
                "review_version_conflict",
            ),
            (
                "Argilla unavailable",
                {"submit_raise": ArgillaUnavailableError("x")},
                503,
                "argilla_unavailable",
            ),
            (
                "Argilla rejecting",
                {"submit_raise": ArgillaRejectedError("x")},
                409,
                "argilla_rejected",
            ),
            (
                "OpenBao failing",
                {"submit_raise": SecretManagerError("x")},
                503,
                "argilla_credential_unavailable",
            ),
            (
                "the identity store refusing",
                {"converge_raise": identities.ArgillaIdentityError("x")},
                403,
                "reviewer_not_authorized",
            ),
        ]
        for label, st, status, detail in cases:
            state.clear()
            state.update(st)
            seen.clear()
            answer = post()
            reached = "submit" in seen
            check(
                "R",
                f"{label}: {answer.status_code} {answer.json()} (expected {status} {detail!r}); "
                f"reached the Argilla write: {reached}",
                answer.status_code == status
                and answer.json() == {"detail": detail}
                and reached
                == (
                    label
                    in (
                        "the store's error",
                        "Argilla unavailable",
                        "Argilla rejecting",
                        "OpenBao failing",
                    )
                ),
            )
    finally:
        for name, value in saved.items():
            setattr(qr, name, value)


def main() -> int:
    part_s()
    part_n()
    part_k()
    part_r()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
