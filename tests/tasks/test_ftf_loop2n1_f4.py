"""FTF-LOOP2N-1-F4 task proof (no database): an Argilla user left without its identity row is
adopted, never answered with an endless "retry later".

`ensure_reviewer_identity` creates a reviewer's Argilla `annotator` user, writes its key to
OpenBao, then inserts the identity row. Before this slice, a create that conflicted (the username
is the identity's own deterministic hash) polled for the row a concurrent winner would commit and
then answered a retryable 503 (FTF-LOOP2N-1-F1). A user whose key write had failed would never get
a row, so every later respond answered that 503 for ever: a permanent condition shown as
transient (Law 17). Now, after the short poll, the existing user is ADOPTED: `find_user` reads it
(id and key) from Argilla, the same key is written to the same OpenBao path, and the row is
inserted -- a winner landing first is returned by the insert's conflict. A user that is not the
`annotator` the Factory creates is never adopted; one gone again is created once more; otherwise
the typed, non-retryable 409 `reviewer_identity_orphaned`.

C  `ArgillaClient.find_user`, over a replaced transport: the user named exactly `username` is read
   whole with `get_user` (its id from the listing); a near name (other case, a prefix, a suffix) is
   not it (None); a listing past MAX_PAGE_ITEMS, or not a list, is refused.
A  `ensure_reviewer_identity`, with its session, OpenBao write, row insert and clock replaced:
   a create binds the new user; a conflict whose row appears returns it (no lookup, no write); a
   conflict with no row adopts the annotator found (its key written to its own path, the row
   inserted with its id); a user found with another role is `ReviewerIdentityOrphanedError` with
   nothing written; a user not found is created once more and bound; not found twice is
   `ReviewerIdentityOrphanedError`; an adoption whose insert conflicts returns the winner's row.
R  through FastAPI's TestClient: `respond` and `sync_reviewers` answer the orphaned error as 409
   `reviewer_identity_orphaned` (no Retry-After; sync with its progress); the code is in
   ERROR_STATUS as 409; `reviewer_identity_pending` and its error class are gone.

The behaviour on a real server and PostgreSQL, against a local Argilla and OpenBao (an orphan
adopted after a failed key write, the two-respond race, a user that is gone, one with another role)
is tests/integration/test_ftf_loop2n1_f4_off_loop.py.
"""

from __future__ import annotations

import contextlib
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

CID = "FTF-LOOP2N-1-F4"
FAILURES: list[str] = []


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


def _outcome(fn: Any) -> Any:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - the type is what is checked
        return type(exc).__name__


def part_c() -> None:
    from packages.integrations.argilla import client as _client
    from packages.security.url_policy import ConnectionPolicy

    c: Any = _client
    policy = ConnectionPolicy(
        name="t", allowed_schemes=frozenset({"http"}), allowed_ports=frozenset({80})
    )
    api: Any = c.ArgillaClient("http://argilla.example", policy, api_key="k")
    name = "sovra-" + "a" * 24
    uid, other = str(uuid.UUID(int=7)), str(uuid.UUID(int=8))
    listing: dict[str, Any] = {}
    reads: list[str] = []

    def call(method: str, path: str, **_k: Any) -> Any:
        if path == "/users":
            return listing["value"]
        reads.append(path)
        return {
            "id": path.rsplit("/", 1)[1],
            "username": name,
            "role": "annotator",
            "api_key": "key-1",
        }

    api._call = call
    listing["value"] = {
        "items": [
            {"id": other, "username": name.upper()},
            {"id": other, "username": name + "x"},
            {"id": other, "username": name[:-1]},
            {"id": uid, "username": name},
        ]
    }
    got = api.find_user(name)
    check(
        "C",
        f"the exact name is read whole: {getattr(got, 'id', got)} via {reads}",
        getattr(got, "id", None) == uid
        and getattr(got, "api_key", None) == "key-1"
        and reads == [f"/users/{uid}"],
    )
    reads.clear()
    listing["value"] = {
        "items": [{"id": other, "username": name.upper()}, {"id": other, "username": name + "x"}]
    }
    got = _outcome(lambda: api.find_user(name))
    check("C", f"a near name is not it: {got} (reads {reads})", got is None and reads == [])
    listing["value"] = {"items": [{"id": other, "username": "u"}] * (c.MAX_PAGE_ITEMS + 1)}
    got = _outcome(lambda: api.find_user(name))
    check(
        "C",
        f"a listing past the page bound ({c.MAX_PAGE_ITEMS}) is refused: {got}",
        got == "ArgillaRejectedError",
    )
    listing["value"] = {"items": [{"id": other, "username": "u"}] * c.MAX_PAGE_ITEMS}
    got = _outcome(lambda: api.find_user(name))
    check("C", f"a listing exactly at the bound is read: {got}", got is None)
    listing["value"] = {"items": "nope"}
    got = _outcome(lambda: api.find_user(name))
    check("C", f"a listing that is not a list is refused: {got}", got == "ArgillaRejectedError")
    listing["value"] = {"items": [{"id": other, "username": name}]}
    real_call = call

    def mismatched(method: str, path: str, **k: Any) -> Any:
        found = real_call(method, path, **k)
        if path != "/users":
            found = {**found, "id": uid}
        return found

    api._call = mismatched
    got = _outcome(lambda: api.find_user(name))
    check("C", f"a readback with another id is refused: {got}", got == "ArgillaRejectedError")

    def renamed(method: str, path: str, **k: Any) -> Any:
        found = real_call(method, path, **k)
        if path != "/users":
            found = {**found, "username": name + "x"}
        return found

    api._call = renamed
    got = _outcome(lambda: api.find_user(name))
    check("C", f"a readback with another username is refused: {got}", got == "ArgillaRejectedError")

    def readback(listed_id: str, back_id: str, back_name: str, asked: str) -> Any:
        def stub(method: str, path: str, **_k: Any) -> Any:
            if path == "/users":
                return {"items": [{"id": listed_id, "username": asked}]}
            return {"id": back_id, "username": back_name, "role": "annotator", "api_key": "k"}

        api._call = stub
        return _outcome(lambda: api.find_user(asked))

    hexy = str(uuid.UUID(int=0xABCDEF))
    got = readback(hexy, hexy.upper(), name, name)
    check(
        "C",
        f"a readback id differing only in case is refused: {got}",
        got == "ArgillaRejectedError",
    )
    got = readback(hexy.upper(), hexy, name, name)
    check(
        "C", f"a listed id differing only in case is refused: {got}", got == "ArgillaRejectedError"
    )
    got = readback(uid, uid, name.upper(), name)
    check(
        "C",
        f"a readback name differing only in case is refused: {got}",
        got == "ArgillaRejectedError",
    )
    mixed_exact = "Sovra-" + "B" * 24
    got = readback(uid, uid, mixed_exact, mixed_exact)
    check(
        "C",
        f"a mixed-case name listed and read back exactly is found: {getattr(got, 'username', got)}",
        getattr(got, "username", None) == mixed_exact,
    )
    api._call = call
    sent: list[Any] = []

    class Own:
        def call(self, method: str, path: str, **_k: Any) -> Any:
            sent.append((method, path))
            return {"items": [{"id": uid, "name": "ws-1"}]}

    keys: list[str] = []

    def own_transport(key: str) -> Any:
        keys.append(key)
        return Own()

    api.transport.with_api_key = own_transport
    member = c.ArgillaUser(id=uid, username=name, role="annotator", api_key="their-key")
    got = _outcome(lambda: [w.name for w in api.workspaces_of(member)])
    check(
        "C",
        f"workspaces are read under the user's own key: {got} via {keys} {sent}",
        got == ["ws-1"] and keys == ["their-key"] and sent == [("GET", "/me/workspaces")],
    )
    plain: Any = c.ArgillaTransport("http://argilla.example", policy, api_key="owner", timeout=3.5)
    got = _outcome(lambda: plain.with_api_key(""))
    check("C", f"an empty user key is refused: {got}", got == "ArgillaRejectedError")
    clone = plain.with_api_key("their-key")
    check(
        "C",
        "the user transport keeps the server, policy and deadline, with the user's key",
        (clone._base, clone._policy, clone._timeout, clone._api_key)
        == (plain._base, plain._policy, plain._timeout, "their-key"),
    )
    mixed = "Sovra-" + "A" * 24
    listing["value"] = {"items": [{"id": uid, "username": mixed.lower()}]}
    got = _outcome(lambda: api.find_user(mixed))
    check("C", f"a name is never case-folded to match: {got} (reads {reads})", got is None)
    listed: list[str] = []

    def listing_call(method: str, path: str, **_k: Any) -> Any:
        listed.append(path)
        return {"items": []}

    api._call = listing_call
    got = _outcome(lambda: api.find_user("not a name!"))
    check(
        "C",
        f"a name that is not identifier-shaped is refused before any call: {got} ({listed})",
        got == "ArgillaRejectedError" and listed == [],
    )


def part_a() -> None:
    from packages.integrations.argilla.client import ArgillaConflictError, ArgillaUser
    from sqlalchemy.exc import IntegrityError

    from app.reviews import argilla_identity_store as _ids

    ids: Any = _ids
    org = uuid.UUID(int=71)
    state: dict[str, Any] = {}

    @contextlib.contextmanager
    def session(_factory: Any, _org: Any) -> Any:
        yield SimpleNamespace(flush=lambda: None, rollback=lambda: None)

    def identity_row(*_a: Any, **_k: Any) -> Any:
        state["polls"] += 1
        return state.get("row") if state.get("row_after_conflict") else None

    def execute(_s: Any, _o: Any, _stmt: Any, params: Any = None) -> Any:
        if state.get("insert_conflicts"):
            state["row_after_conflict"] = True
            raise IntegrityError("INSERT", {}, Exception("dup"))
        state["inserted"] = params
        return SimpleNamespace(first=lambda: (uuid.UUID(int=72), "active"))

    def user(uid: int, role: str = "annotator") -> ArgillaUser:
        return ArgillaUser(
            id=str(uuid.UUID(int=uid)), username="u", role=role, api_key=f"key-{uid}"
        )

    class Client:
        def create_user(self, **_k: Any) -> Any:
            state["creates"] += 1
            plan = state["creates_plan"].pop(0)
            if plan == "conflict":
                raise ArgillaConflictError("exists")
            return plan

        def find_user(self, username: str) -> Any:
            state["finds"].append(username)
            return state["finds_plan"].pop(0)

        def workspaces_of(self, found: Any) -> Any:
            state["ws_keys"].append(found.api_key)
            if state.get("row_on_member"):
                state["row_after_conflict"] = True
            return state.get("member", [])

    names = (
        "tenant_scoped_session",
        "_identity_row",
        "store_secret_ref",
        "execute_tenant_scoped",
        "set_tenant_context",
    )
    saved = {n: getattr(ids, n) for n in names}
    saved_sleep = ids.time.sleep
    ids.tenant_scoped_session = session
    ids._identity_row = identity_row
    ids.store_secret_ref = lambda **k: state["stored"].append(k) or f"ref:{k['path']}"
    ids.execute_tenant_scoped = execute
    ids.set_tenant_context = lambda *_a: None
    ids.time.sleep = lambda _s: None

    def run(creates: list[Any], finds: list[Any], **extra: Any) -> Any:
        state.clear()
        state.update(
            polls=0,
            creates=0,
            finds=[],
            stored=[],
            ws_keys=[],
            creates_plan=creates,
            finds_plan=finds,
            **extra,
        )
        return _outcome(
            lambda: ids.ensure_reviewer_identity(
                lambda: None,
                organization_id=org,
                issuer="https://i",
                subject="s",
                client=Client(),
                openbao_config=object(),
            )
        )

    try:
        got = run([user(1)], [])
        check(
            "A",
            f"a create binds the new user: {getattr(got, 'argilla_user_id', got)}; "
            f"OpenBao paths {[k['path'] for k in state['stored']]}",
            getattr(got, "argilla_user_id", None) == user(1).id
            and [k["value"] for k in state["stored"]] == ["key-1"]
            and state["finds"] == [],
        )
        row = SimpleNamespace(status="active", id=uuid.uuid4(), argilla_user_id="w")
        state_row = {"row": row}
        got = run(["conflict"], [], row_after_conflict=True, **state_row)
        check(
            "A",
            f"a conflict whose row appears returns it: {got is row}; lookups "
            f"{state['finds']}, writes {len(state['stored'])}",
            got is row and state["finds"] == [] and state["stored"] == [],
        )
        got = run(["conflict"], [user(3)])
        path = f"argilla-reviewers/{org}/{user(3).id}"
        check(
            "A",
            f"a conflict with no row adopts the annotator found: "
            f"{getattr(got, 'argilla_user_id', got)}; written "
            f"{[k['path'] for k in state['stored']]}; "
            f"inserted user {state.get('inserted', {}).get('argilla_user_id')}",
            getattr(got, "argilla_user_id", None) == user(3).id
            and [(k["path"], k["value"]) for k in state["stored"]] == [(path, "key-3")]
            and state["inserted"]["argilla_user_id"] == user(3).id
            and state["polls"] >= ids._CONFLICT_POLL_ATTEMPTS
            and state["creates"] == 1
            and state["ws_keys"] == ["key-3"],
        )
        got = run(["conflict"], [user(7)], member=["someone-elses-workspace"])
        check(
            "A",
            f"an annotator that already belongs to a workspace is not adopted: {got}; workspaces "
            f"read with {state['ws_keys']}; written {state['stored']}",
            got == "ReviewerIdentityOrphanedError"
            and state["ws_keys"] == ["key-7"]
            and state["stored"] == []
            and "inserted" not in state,
        )
        got = run(["conflict"], [user(4, role="admin")])
        check(
            "A",
            f"a user found with another role is not adopted: {got}; written " f"{state['stored']}",
            got == "ReviewerIdentityOrphanedError"
            and state["stored"] == []
            and "inserted" not in state,
        )
        got = run(["conflict"], [user(6, role=" Annotator")])
        check(
            "A",
            f"a role is compared exactly, never normalized: {got}",
            got == "ReviewerIdentityOrphanedError" and state["stored"] == [],
        )
        got = run(["conflict", user(5)], [None])
        check(
            "A",
            f"a user not found is created once more and bound: "
            f"{getattr(got, 'argilla_user_id', got)} after {state['creates']} creates",
            getattr(got, "argilla_user_id", None) == user(5).id
            and state["creates"] == 2
            and [k["value"] for k in state["stored"]] == ["key-5"],
        )
        got = run(["conflict", "conflict"], [None, None])
        check(
            "A",
            f"not found twice: {got} after {state['creates']} creates, "
            f"{len(state['finds'])} lookups",
            got == "ReviewerIdentityOrphanedError"
            and state["creates"] == 2
            and len(state["finds"]) == 2
            and state["stored"] == [],
        )
        winner = ids.ReviewerIdentityRecord(
            id=uuid.uuid4(),
            organization_id=org,
            issuer="https://i",
            subject="s",
            argilla_user_id=user(8).id,
            credential_secret_ref="ref",
            status="active",
        )
        got = run(["conflict"], [user(8)], member=["w"], row_on_member=True, row=winner)
        check(
            "A",
            f"a member whose winner's row appears meanwhile returns that row: {got is winner}",
            got is winner and state["stored"] == [] and "inserted" not in state,
        )
        got = run(["conflict"], [user(6)], insert_conflicts=True, row=row)
        check(
            "A",
            f"an adoption whose insert conflicts returns the winner's row: {got is row}",
            got is row and [k["value"] for k in state["stored"]] == ["key-6"],
        )
        check(
            "A",
            "ReviewerIdentityOrphanedError is an ArgillaIdentityError; the pending error "
            "is gone",
            issubclass(ids.ReviewerIdentityOrphanedError, ids.ArgillaIdentityError)
            and not hasattr(ids, "ReviewerIdentityPendingError"),
        )
    finally:
        for n, v in saved.items():
            setattr(ids, n, v)
        ids.time.sleep = saved_sleep


def part_r() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role
    from app.reviews import argilla_identity_store as identities
    from app.reviews import review_queue_routes as _qr

    qr: Any = _qr
    org, project, queue_id, scope_id = (uuid.UUID(int=n) for n in (81, 82, 83, 84))

    class _Rows:
        def __init__(self, rows: list[Any], scalar: Any = None) -> None:
            self.rows, self._scalar = rows, scalar

        def scalar(self) -> Any:
            return self._scalar

        def all(self) -> list[Any]:
            return self.rows

    @contextlib.contextmanager
    def session_for(_f: Any, _c: Any) -> Any:
        yield object()

    def execute(_s: Any, _o: Any, statement: Any, _p: Any = None) -> _Rows:
        if "FROM argilla_review_scopes WHERE project_id" in str(statement):
            return _Rows([], scope_id)
        return _Rows([("https://i", "reviewer-2", uuid.UUID(int=85), "active")])

    def converge(*_a: Any, **_k: Any) -> Any:
        raise identities.ReviewerIdentityOrphanedError("orphaned")

    replaced = {
        "tenant_scoped_session_for": session_for,
        "execute_tenant_scoped": execute,
        "_queue_row": lambda *_a, **_k: SimpleNamespace(
            id=queue_id, dataset_id=uuid.UUID(int=86), scope_id=scope_id
        ),
        "_item_exists": lambda *_a, **_k: True,
        "dataset_visibility": lambda *_a, **_k: (True, True),
        "read_scope_binding": lambda *_a, **_k: SimpleNamespace(scope_id=scope_id),
        "endpoint_of": lambda *_a, **_k: SimpleNamespace(transport=lambda k=None: k),
        "require_binding_unchanged": lambda *_a: None,
        "_scope_record": lambda *_a, **_k: "scope-record",
        "_owner_client": lambda _e: "owner-client",
        "_converge_reviewer": converge,
    }
    saved = {name: getattr(qr, name) for name in replaced}
    for name, value in replaced.items():
        setattr(qr, name, value)
    try:
        app = FastAPI()
        app.include_router(
            qr.build_review_queue_router(
                lambda: None,
                principal_resolver=lambda _r: AuthenticatedPrincipal("https://i", "admin-1"),
                role_lookup=lambda *_: Role.ORGANIZATION_ADMIN,
                openbao_factory=lambda: "openbao-config",
                storage_factory=lambda: None,
                argilla_policy_factory=lambda: None,
            )
        )
        client = TestClient(app, raise_server_exceptions=False)
        base = f"/api/v1/organizations/{org}/projects/{project}/reviews"
        r = client.post(
            f"{base}/{queue_id}/responses",
            json={"record_id": "rec-1", "decision": "accept", "expected_version": 0},
        )
        check(
            "R",
            f"respond meeting an orphaned identity: {r.status_code} {r.json()} "
            f"(Retry-After {r.headers.get('retry-after')})",
            r.status_code == 409
            and r.json() == {"detail": "reviewer_identity_orphaned"}
            and "retry-after" not in r.headers,
        )
        r = client.post(f"{base}/reviewers/sync")
        check(
            "R",
            f"sync_reviewers meeting one: {r.status_code} {r.json()}",
            r.status_code == 409
            and r.json()
            == {
                "detail": "reviewer_identity_orphaned",
                "progress": {"members": 0, "removed": 0, "revocations_completed": 0, "revoked": 0},
            }
            and "retry-after" not in r.headers,
        )
    finally:
        for name, value in saved.items():
            setattr(qr, name, value)
    check(
        "R",
        "reviewer_identity_orphaned is 409; reviewer_identity_pending is gone",
        qr.ERROR_STATUS.get("reviewer_identity_orphaned") == 409
        and "reviewer_identity_pending" not in qr.ERROR_STATUS
        and not hasattr(qr, "IDENTITY_PENDING_RETRY_AFTER_S"),
    )


def main() -> int:
    part_c()
    part_a()
    part_r()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
