"""FTF-LOOP-F1 / FTF-LOOP-F2 task proof (no database): typed failures where the GitHub and
target-connection handlers answered an untyped 500.

F1 `http.client.RemoteDisconnected` (GitHub accepted the connection and dropped it) is both an
   OSError and an `http.client.HTTPException`, and the outbound guard re-raises HTTPException
   unwrapped. The four GitHub call sites the handlers reach (`list_branches`,
   `resolve_ref_to_commit`, `list_accessible_repositories`, and the snapshot resolver's `_get`) now
   turn it into `GitHubConnectionError` ("could not reach GitHub ..."), which the routes already
   answer as a typed 502, the same as a timeout. A fetch that raises it yields that error with the
   original as its cause; an unrelated error (a ValueError) still propagates unchanged. An
   HTTPException is named by its class only (its message can quote peer bytes, and a peer that
   reflects the request would echo the Authorization header); so is the outbound guard's own
   failure (FTF-LOOP-F3: its socket/TLS text has no place in a client answer).
F2 target connection `create`, through FastAPI's TestClient with the session and the CRUD call
   replaced: `SecretBackendError` is 503 `secret_manager_unavailable`; an IntegrityError on the
   display-name unique constraint is 409 `display_name_taken`; an IntegrityError on any other
   constraint is still a server error (500), never a conflict it is not.

The behaviour on a real server and PostgreSQL (dropping peers, a duplicate name, eight creates at
once) is tests/integration/test_ftf_loop_f1f2_typed_errors.py.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from packages.litellm_client.secret_manager_integration import (  # noqa: E402
    SecretAccessDeniedError,
    SecretBackendError,
)
from packages.security.outbound_guard import GuardedResponse, OutboundGuardError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.target_connectors import github_accessible_repository_listing as listing  # noqa: E402
from app.target_connectors import github_branch_ref_resolver as refs  # noqa: E402
from app.target_connectors import github_source_snapshot_resolver as snapshots  # noqa: E402
from app.target_connectors import target_application_connection_routes as tr  # noqa: E402
from app.target_connectors.github_app_token_read_only_secret_integration import (  # noqa: E402
    GitHubConnectionError,
)
from app.target_connectors.target_application_connection_crud import (  # noqa: E402
    ProjectNotFoundError,
    TargetApplicationConnectionConfigurationError,
)

CID = "FTF-LOOP-F1F2"
FAILURES: list[str] = []


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}")
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _raising(exc: BaseException) -> Any:
    def fetch(*_a: Any, **_k: Any) -> Any:
        raise exc

    return fetch


def part_f1() -> None:
    policy = ConnectionPolicy(name="f1", allowed_schemes=frozenset({"https"}))
    calls = {
        "list_branches": lambda fetch: refs.list_branches(
            token="t", repository_identity="acme/widgets", fetch=fetch, security_profile="standard"
        ),
        "resolve_ref_to_commit": lambda fetch: refs.resolve_ref_to_commit(
            token="t",
            repository_identity="acme/widgets",
            ref="main",
            fetch=fetch,
            security_profile="standard",
        ),
        "list_accessible_repositories": lambda fetch: listing.list_accessible_repositories(
            token="t", fetch=fetch, security_profile="standard"
        ),
        "snapshot _get": lambda fetch: snapshots._get(
            "https://api.github.com/x",
            credential="t",
            policy=policy,
            fetch=fetch,
            timeout=5.0,
            context="to read the tree",
        ),
    }
    for name, call in calls.items():
        dropped = http.client.RemoteDisconnected("Remote end closed connection without response")
        try:
            call(_raising(dropped))
            got: Any = "returned"
        except BaseException as exc:  # noqa: BLE001 -- the proof inspects the type
            got = exc
        check(
            "F1",
            f"{name}: a dropped connection becomes {type(got).__name__} "
            f"({str(got)[:70]!r}), caused by the drop",
            isinstance(got, GitHubConnectionError)
            and str(got).startswith("could not reach GitHub")
            and got.__cause__ is dropped,
        )
        # The CP check: an HTTPException's message can quote the bytes the peer sent, and a
        # reflecting peer would hand back the Authorization header. The typed error names the
        # class only; the outbound guard's own (local) failure text is kept.
        reflected = http.client.BadStatusLine("Authorization: Bearer ghp_loopf_secret")
        try:
            call(_raising(reflected))
            echoed: Any = "returned"
        except BaseException as exc:  # noqa: BLE001
            echoed = exc
        check(
            "F1",
            f"{name}: a reflected credential in the peer's bytes is not echoed "
            f"({str(echoed)[-70:]!r})",
            isinstance(echoed, GitHubConnectionError)
            and "ghp_loopf_secret" not in str(echoed)
            and "Authorization" not in str(echoed)
            and str(echoed).endswith("(BadStatusLine)")
            and echoed.__cause__ is reflected,
        )
        # FTF-LOOP-F3 (Control plane): the guard's socket/TLS text is not passed through either.
        guard = OutboundGuardError("connection to 'api.github.com' failed: timed out")
        try:
            call(_raising(guard))
            guarded: Any = "returned"
        except BaseException as exc:  # noqa: BLE001
            guarded = exc
        check(
            "F1",
            f"{name}: the outbound guard's failure is named by class only ({str(guarded)[-50:]!r})",
            isinstance(guarded, GitHubConnectionError)
            and "timed out" not in str(guarded)
            and str(guarded).endswith("the connection failed (OutboundGuardError)"),
        )
        # Every HTTPException the guard re-raises (not only RemoteDisconnected) is the typed
        # failure: a truncated body, an over-long header line, a garbled status line.
        for broken in (
            http.client.IncompleteRead(b"par", 10),
            http.client.LineTooLong("header line"),
            http.client.BadStatusLine("GARBAGE"),
        ):
            try:
                call(_raising(broken))
                typed: Any = "returned"
            except BaseException as exc:  # noqa: BLE001
                typed = exc
            check(
                "F1",
                f"{name}: {type(broken).__name__} becomes {type(typed).__name__}",
                isinstance(typed, GitHubConnectionError)
                and typed.__cause__ is broken
                and str(typed).endswith(f"({type(broken).__name__})"),
            )
        unrelated = ValueError("not a connection failure")
        try:
            call(_raising(unrelated))
            other: Any = "returned"
        except BaseException as exc:  # noqa: BLE001
            other = exc
        check(
            "F1",
            f"{name}: an unrelated error still propagates unchanged ({type(other).__name__})",
            other is unrelated,
        )


def part_f1_page() -> None:
    """The success and status paths next to the F1 hunk in `list_branches` (no network)."""
    sha = "a" * 40
    body = json.dumps([{"name": "main", "commit": {"sha": sha}}]).encode()

    def answering(status: int, headers: dict[str, str]) -> Any:
        def fetch(*_a: Any, **_k: Any) -> GuardedResponse:
            return GuardedResponse(
                status=status, headers=headers, body=body, final_url="https://api.github.com/x"
            )

        return fetch

    link = '<https://api.github.com/x?page=3>; rel="next"'
    page = refs.list_branches(
        token="t",
        repository_identity="acme/widgets",
        page=2,
        per_page=50,
        fetch=answering(200, {"Link": link}),
        security_profile="standard",
    )
    check(
        "F1",
        f"list_branches: a 200 page is parsed ({page!r})"[:160],
        [(b.name, b.list_time_commit_sha) for b in page.branches] == [("main", sha)]
        and page.page == 2
        and page.per_page == 50
        and page.has_next_page is True,
    )
    try:
        refs.list_branches(
            token="t",
            repository_identity="acme/widgets",
            fetch=answering(404, {}),
            security_profile="standard",
        )
        refused: Any = "returned"
    except BaseException as exc:  # noqa: BLE001
        refused = exc
    check(
        "F1",
        f"list_branches: a 404 is a typed failure, never a parsed page ({type(refused).__name__})",
        isinstance(refused, GitHubConnectionError),
    )


class _Diag:
    def __init__(self, name: str) -> None:
        self.constraint_name = name


class _Orig(Exception):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.diag = _Diag(name)


def part_f2() -> None:
    org, project = uuid.UUID(int=30), uuid.UUID(int=31)
    outcome: dict[str, BaseException | None] = {"raise": None}
    seen: dict[str, Any] = {}

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def create(_session: Any, _ctx: Any, **kwargs: Any) -> str:
        seen.update(kwargs)
        if outcome["raise"] is not None:
            raise outcome["raise"]
        return "created-row"

    replaced = {
        "tenant_scoped_session_for": session_for,
        "create_target_application_connection": create,
        "_serialize": lambda row: {"row": row},
        # FTF-H012-F6: the route snapshots what its cleanup needs from the created row
        "created_connection_credential": lambda row, _session: row,
    }
    saved = {name: getattr(tr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(tr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            tr.build_target_application_connection_router(
                lambda: None,  # type: ignore[arg-type,return-value]
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                secret_manager_config_factory=lambda: None,
            )
        )
        client = TestClient(app, raise_server_exceptions=False)
        path = f"/api/v1/organizations/{org}/projects/{project}/target-connections"
        body = {
            "connector_type": "github",
            "display_name": "widgets",
            "repository_identity": "acme/widgets",
            "repository_url_redacted": "https://github.com/acme/widgets",
            "credential": "ghp_x",
        }
        unique = "uq_target_application_connections_project_id_display_name"
        for label, exc, status, answer in (
            (
                "the secret manager failing",
                SecretBackendError("secret backend request failed"),
                503,
                {"detail": "secret_manager_unavailable"},
            ),
            (
                "the secret manager refusing the Factory's token (403, FTF-H012-F2)",
                SecretAccessDeniedError("secret backend denied access"),
                503,
                {"detail": "secret_manager_unavailable"},
            ),
            (
                "the display-name unique constraint",
                IntegrityError("INSERT", {}, _Orig(unique)),
                409,
                {"detail": "display_name_taken"},
            ),
            (
                "another constraint",
                IntegrityError("INSERT", {}, _Orig("fk_some_other_constraint")),
                500,
                None,
            ),
            (
                "a missing project",
                ProjectNotFoundError("no such project"),
                404,
                {"detail": "project_not_found"},
            ),
            (
                "a configuration error",
                TargetApplicationConnectionConfigurationError("secret manager not configured"),
                503,
                {"detail": "secret manager not configured"},
            ),
            ("a validation error", ValueError("display_name is blank"), 400, None),
        ):
            outcome["raise"] = exc
            got = client.post(path, json=body)
            payload = got.json() if status != 500 else None
            expected = answer if answer is not None or status == 500 else {"detail": str(exc)}
            check(
                "F2",
                f"{label} answers {got.status_code} {payload} (expected {status} {expected})",
                got.status_code == status and payload == expected,
            )
        # The other constraint is re-raised as itself, not lost into a later error.
        outcome["raise"] = other = IntegrityError("INSERT", {}, _Orig("fk_some_other_constraint"))
        try:
            TestClient(app, raise_server_exceptions=True).post(path, json=body)
            escaped: Any = "returned"
        except BaseException as exc:  # noqa: BLE001
            escaped = exc
        check(
            "F2",
            f"another constraint escapes as the IntegrityError itself ({type(escaped).__name__})",
            escaped is other,
        )
        outcome["raise"] = None
        got = client.post(path, json=body)
        check(
            "F2",
            f"a create that succeeds is still 201 ({got.status_code}), access_mode defaulting to "
            f"{seen.get('access_mode')!r}",
            got.status_code == 201 and seen.get("access_mode") == "read_only",
        )
        got = client.post(path, json={**body, "access_mode": "read_write"})
        check(
            "F2",
            f"an explicit access_mode is passed through ({seen.get('access_mode')!r})",
            got.status_code == 201 and seen.get("access_mode") == "read_write",
        )
    finally:
        for name, value in saved.items():
            setattr(tr, name, value)


def main() -> int:
    part_f1()
    part_f1_page()
    part_f2()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
