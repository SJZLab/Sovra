"""FTF-LOOP-F3 task proof (no database): the FTF-LOOP-F1F2 pre-review advisories.

O  target connection create writes no secret it cannot keep. The row is inserted and flushed
   first, so a display name already used (the unique constraint) fails before any secret is
   written; the secret is written next, and if that write or anything after it fails, the secret
   at this connection's own path is removed (best effort, never replacing the create's own
   error). A create without a credential touches the secret manager not at all.
P  target connection PATCH to a display name already used answers 409 `display_name_taken`;
   another constraint is still re-raised as itself.
G  GitHub's own JSON values are not quoted in the typed failures: names, paths and types are
   dropped; every Git object id GitHub returns (a resolved commit, a commit's tree, a tree
   entry) must be 40 or 64 lowercase hex where it is parsed, so it is safe to print and to put
   in the next request's URL. `validate_github_repository_access` (FTF-04A02, no route caller)
   gets the routed sites' treatment: an http.client.HTTPException is the typed failure, named
   by class only, and the peer's full_name is not quoted.
B  the outbound guard's own failure text (a DNS failure with the resolver's detail, a TLS
   verification message naming the peer's certificate) is not passed through either: every
   typed GitHub connection failure names the exception by class only.

The live behaviour (a real KV store, PostgreSQL, eight creates at once, a secret write that
lands but whose answer is dropped) is tests/integration/test_ftf_loop_f3_create_patch.py.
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
    OpenBaoConfig,
    SecretBackendError,
    build_secret_ref,
)
from packages.security.outbound_guard import GuardedResponse, OutboundGuardError  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.auth.rbac_middleware import AuthenticatedPrincipal, Role  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402
from app.target_connectors import github_accessible_repository_listing as listing  # noqa: E402
from app.target_connectors import github_branch_ref_resolver as refs  # noqa: E402
from app.target_connectors import github_source_snapshot_resolver as snapshots  # noqa: E402
from app.target_connectors import target_application_connection_crud as crud  # noqa: E402
from app.target_connectors import target_application_connection_routes as tr  # noqa: E402
from app.target_connectors.github_app_token_read_only_secret_integration import (  # noqa: E402
    GitHubConnectionError,
    validate_github_repository_access,
    validate_peer_sha,
)

CID = "FTF-LOOP-F3"
FAILURES: list[str] = []
UNIQUE = "uq_target_application_connections_project_id_display_name"
PEER_SECRET = "ghp_PEER_REFLECTED_x"


def check(part: str, label: str, ok: object) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} [{CID} {part}] {label}", flush=True)
    if not ok:
        FAILURES.append(f"{part}: {label}")


class _Diag:
    def __init__(self, name: str) -> None:
        self.constraint_name = name


class _Orig(Exception):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.diag = _Diag(name)


def _caught(call: Any) -> Any:
    try:
        return call()
    except BaseException as exc:  # noqa: BLE001 -- the proof inspects what was raised
        return exc


# --- O: create ------------------------------------------------------------------------------


class _Session:
    def __init__(
        self,
        events: list[str],
        flush_error: BaseException | None,
        late_error: BaseException | None = None,
    ) -> None:
        self.events = events
        self.flush_error = flush_error
        self.late_error = late_error

    def add(self, _row: Any) -> None:
        self.events.append("add")

    def flush(self) -> None:
        first = "flush" not in self.events
        self.events.append("flush")
        error = self.flush_error if first else self.late_error
        if error is not None:
            raise error


def part_o() -> None:
    config = OpenBaoConfig(address="http://127.0.0.1:1", token="t")
    context = TenantContext(organization_id=uuid.UUID(int=40))
    actor = crud.ActorInfo(actor_type="user", actor_id="admin", request_id="r")
    events: list[str] = []
    knobs: dict[str, Any] = {}

    def store(**kwargs: Any) -> str:
        events.append(f"store {kwargs['path']}")
        knobs["stored_value"] = kwargs["value"]
        if knobs.get("store_error") is not None:
            raise knobs["store_error"]
        return build_secret_ref(mount=kwargs["mount"], path=kwargs["path"], field=kwargs["field"])

    def delete(ref: str, *, config: Any) -> None:
        events.append(f"delete {ref}")
        if knobs.get("delete_error") is not None:
            raise knobs["delete_error"]

    def audit(*_a: Any, **_k: Any) -> None:
        events.append("audit")
        if knobs.get("audit_error") is not None:
            raise knobs["audit_error"]

    replaced = {
        "_authorize_project_or_raise": lambda *_a: None,
        "store_secret_ref": store,
        "delete_secret_ref": delete,
        "write_audit_event": audit,
    }
    saved = {name: getattr(crud, name) for name in replaced}
    for name, value in replaced.items():
        setattr(crud, name, value)

    def create(
        *,
        flush_error: BaseException | None = None,
        late_error: BaseException | None = None,
        credential: str | None = "ghp_x",
    ) -> Any:
        events.clear()
        return _caught(
            lambda: crud.create_target_application_connection(
                _Session(events, flush_error, late_error),  # type: ignore[arg-type]
                context,
                project_id=uuid.UUID(int=41),
                connector_type="github" if credential else "local_repository",
                display_name="widgets",
                repository_identity="acme/widgets",
                repository_url_redacted="https://github.com/acme/widgets" if credential else None,
                default_branch=None,
                selected_branch=None,
                credential=credential,
                secret_manager_config=config,
                actor=actor,
            )
        )

    try:
        row = create()
        stores = [e for e in events if e.startswith("store")]
        check(
            "O",
            f"a create flushes the row before writing the secret, then audits: {events}",
            [e.split(" ")[0] for e in events] == ["add", "flush", "store", "audit", "flush"]
            and stores == [f"store target-connections/{context.organization_id}/{row.id}"]
            and row.credential_secret_ref
            == f"openbao://secret/target-connections/{context.organization_id}/{row.id}/credential",
        )

        duplicate = IntegrityError("INSERT", {}, _Orig(UNIQUE))
        got = create(flush_error=duplicate)
        check(
            "O",
            f"a duplicate display name fails at the flush, before any secret is written "
            f"({type(got).__name__}): {events}",
            got is duplicate and events == ["add", "flush"],
        )

        knobs["store_error"] = SecretBackendError("secret backend request failed")
        got = create()
        check(
            "O",
            f"a secret write that fails (it may still have landed) is removed at this "
            f"connection's own path, and its error stands ({type(got).__name__}): {events}",
            got is knobs["store_error"]
            and [e.split(" ")[0] for e in events] == ["add", "flush", "store", "delete"]
            and events[-1].startswith("delete openbao://secret/target-connections/"),
        )
        knobs["store_error"] = None

        knobs["audit_error"] = RuntimeError("audit write failed")
        got = create()
        check(
            "O",
            f"a failure after the secret write removes it, and the create's error stands "
            f"({type(got).__name__}): {events}",
            got is knobs["audit_error"]
            and [e.split(" ")[0] for e in events] == ["add", "flush", "store", "audit", "delete"],
        )

        knobs["delete_error"] = SecretBackendError("delete failed too")
        got = create()
        check(
            "O",
            f"a removal that fails never replaces the create's own error ({type(got).__name__})",
            got is knobs["audit_error"] and events[-1].startswith("delete "),
        )
        knobs["audit_error"] = knobs["delete_error"] = None

        late = IntegrityError("INSERT", {}, _Orig("audit_events_pkey"))
        got = create(late_error=late)
        check(
            "O",
            f"the audit row is flushed inside the cleanup, so its failure removes the secret "
            f"({type(got).__name__}): {events}",
            got is late
            and [e.split(" ")[0] for e in events]
            == ["add", "flush", "store", "audit", "flush", "delete"],
        )

        knobs["audit_error"] = RuntimeError("audit write failed")
        knobs["delete_error"] = http.client.IncompleteRead(b"", 10)
        got = create()
        check(
            "O",
            f"a removal failing with any error (here {type(knobs['delete_error']).__name__}) never "
            f"replaces the create's own ({type(got).__name__})",
            got is knobs["audit_error"],
        )
        knobs["audit_error"] = knobs["delete_error"] = None

        create()
        check(
            "O",
            f"the credential written is the caller's own ({knobs.get('stored_value')!r})",
            knobs.get("stored_value") == "ghp_x",
        )

        knobs["audit_error"] = RuntimeError("audit write failed")
        got = create(credential=None)
        check(
            "O",
            f"a failed create without a credential removes nothing ({type(got).__name__}): "
            f"{events}",
            got is knobs["audit_error"] and events == ["add", "flush", "audit"],
        )
        knobs["audit_error"] = None

        events.clear()
        shape = _caught(
            lambda: crud.create_target_application_connection(
                _Session(events, None),  # type: ignore[arg-type]
                context,
                project_id=uuid.UUID(int=41),
                connector_type="github",
                display_name="widgets",
                repository_identity="acme/widgets",
                repository_url_redacted=None,
                default_branch=None,
                selected_branch=None,
                credential="ghp_x",
                secret_manager_config=config,
                actor=actor,
            )
        )
        check(
            "O",
            f"a GitHub connection without its repository URL is refused before any row or "
            f"secret ({type(shape).__name__}): {events}",
            isinstance(shape, crud.TargetApplicationConnectionValidationError) and events == [],
        )

        row = create(credential=None)
        check(
            "O",
            f"a create without a credential never touches the secret manager: {events}",
            events == ["add", "flush", "audit", "flush"] and row.credential_secret_ref is None,
        )

        events.clear()
        no_config = _caught(
            lambda: crud.create_target_application_connection(
                _Session(events, None),  # type: ignore[arg-type]
                context,
                project_id=uuid.UUID(int=41),
                connector_type="github",
                display_name="widgets",
                repository_identity="acme/widgets",
                repository_url_redacted="https://github.com/acme/widgets",
                default_branch=None,
                selected_branch=None,
                credential="ghp_x",
                secret_manager_config=None,
                actor=actor,
            )
        )
        check(
            "O",
            f"a credential with no secret-manager configuration is refused before any row "
            f"({type(no_config).__name__}): {events}",
            isinstance(no_config, crud.TargetApplicationConnectionConfigurationError)
            and events == [],
        )
    finally:
        for name, value in saved.items():
            setattr(crud, name, value)


# --- P: PATCH -------------------------------------------------------------------------------


def part_p() -> None:
    outcome: dict[str, BaseException | None] = {"raise": None}

    @contextlib.contextmanager
    def session_for(_factory: Any, _ctx: Any) -> Any:
        yield object()

    def update(*_a: Any, **_k: Any) -> str:
        if outcome["raise"] is not None:
            raise outcome["raise"]
        return "updated-row"

    replaced = {
        "tenant_scoped_session_for": session_for,
        "update_target_application_connection": update,
        "_serialize": lambda row: {"row": row},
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
        path = (
            f"/api/v1/organizations/{uuid.UUID(int=1)}/projects/{uuid.UUID(int=2)}"
            f"/target-connections/{uuid.UUID(int=3)}"
        )
        outcome["raise"] = IntegrityError("UPDATE", {}, _Orig(UNIQUE))
        got = client.patch(path, json={"display_name": "taken"})
        check(
            "P",
            f"a rename to a display name already used answers {got.status_code} {got.json()}",
            got.status_code == 409 and got.json() == {"detail": "display_name_taken"},
        )
        outcome["raise"] = other = IntegrityError("UPDATE", {}, _Orig("fk_other"))
        escaped = _caught(
            lambda: TestClient(app, raise_server_exceptions=True).patch(
                path, json={"display_name": "x"}
            )
        )
        check(
            "P",
            f"another constraint escapes as the IntegrityError itself ({type(escaped).__name__})",
            escaped is other,
        )
        for label, exc, status, detail in (
            (
                "a connection that is not found",
                crud.TargetApplicationConnectionNotFoundError("gone"),
                404,
                "not_found",
            ),
            (
                "a revoked connection",
                crud.TargetApplicationConnectionStateError("revoked"),
                409,
                "revoked",
            ),
            ("an invalid edit", ValueError("display_name is blank"), 400, "display_name is blank"),
        ):
            outcome["raise"] = exc
            got = client.patch(path, json={"display_name": "x"})
            check(
                "P",
                f"{label} answers {got.status_code} {got.json()}",
                got.status_code == status and got.json() == {"detail": detail},
            )
        outcome["raise"] = None
        got = client.patch(path, json={"display_name": "fresh"})
        check(
            "P",
            f"a rename that succeeds is still 200 ({got.status_code} {got.json()})",
            got.status_code == 200 and got.json() == {"row": "updated-row"},
        )
    finally:
        for name, value in saved.items():
            setattr(tr, name, value)


# --- G: GitHub JSON values ------------------------------------------------------------------


def _answer(body: object, status: int = 200) -> Any:
    def fetch(*_a: Any, **_k: Any) -> GuardedResponse:
        return GuardedResponse(
            status=status,
            headers={},
            body=json.dumps(body).encode(),
            final_url="https://api.github.com/x",
        )

    return fetch


def _clean(exc: object) -> bool:
    return isinstance(exc, GitHubConnectionError) and PEER_SECRET not in str(exc)


def part_g() -> None:
    sha1, sha256 = "a" * 40, "b" * 64
    for good in (sha1, sha256):
        check(
            "G",
            f"validate_peer_sha accepts a {len(good)}-hex id",
            validate_peer_sha(good, what="x") == good,
        )
    for bad in ("A" * 40, "a" * 39, "a" * 41, f"../{PEER_SECRET}", "", None, 7, "g" * 40):
        got = _caught(lambda bad=bad: validate_peer_sha(bad, what="test id"))
        check(
            "G",
            f"validate_peer_sha refuses {str(bad)[:20]!r} without quoting it ({str(got)[:60]!r})",
            _clean(got) and str(got) == "GitHub's own test id is not a real Git object id",
        )

    kw: dict[str, Any] = {"token": "t", "security_profile": "standard"}
    cases = {
        "listing: an entry missing default_branch": lambda: listing.list_accessible_repositories(
            fetch=_answer({"repositories": [{"full_name": PEER_SECRET}]}), **kw
        ),
        "branches: an entry missing commit.sha": lambda: refs.list_branches(
            repository_identity="acme/widgets", fetch=_answer([{"name": PEER_SECRET}]), **kw
        ),
        "resolve: a commit sha that is not a Git object id": lambda: refs.resolve_ref_to_commit(
            repository_identity="acme/widgets",
            ref="main",
            fetch=_answer({"sha": f"../{PEER_SECRET}"}),
            **kw,
        ),
        "snapshot: a tree.sha that is not a Git object id": lambda: snapshots.fetch_commit_tree_sha(
            repository_identity="acme/widgets",
            commit_sha=sha1,
            fetch=_answer({"tree": {"sha": f"x/{PEER_SECRET}"}}),
            **kw,
        ),
        "snapshot: a tree entry of an unexpected type": lambda: snapshots.list_tree_recursive(
            repository_identity="acme/widgets",
            tree_sha=sha1,
            fetch=_answer({"tree": [{"path": "a", "type": PEER_SECRET, "mode": "1", "sha": sha1}]}),
            **kw,
        ),
        "snapshot: a tree entry sha that is not a Git object id": lambda: (
            snapshots.list_tree_recursive(
                repository_identity="acme/widgets",
                tree_sha=sha1,
                fetch=_answer(
                    {"tree": [{"path": "a", "type": "blob", "mode": "1", "sha": PEER_SECRET}]}
                ),
                **kw,
            )
        ),
        "snapshot: an absolute tree entry path": lambda: snapshots.list_tree_recursive(
            repository_identity="acme/widgets",
            tree_sha=sha1,
            fetch=_answer(
                {"tree": [{"path": f"/{PEER_SECRET}", "type": "blob", "mode": "1", "sha": sha1}]}
            ),
            **kw,
        ),
        "snapshot: a '..' tree entry path": lambda: snapshots.list_tree_recursive(
            repository_identity="acme/widgets",
            tree_sha=sha1,
            fetch=_answer(
                {"tree": [{"path": f"../{PEER_SECRET}", "type": "blob", "mode": "1", "sha": sha1}]}
            ),
            **kw,
        ),
        "validate: a full_name that does not match": lambda: (
            validate_github_repository_access(
                "acme/widgets",
                access_mode="read_only",
                fetch=_answer({"full_name": PEER_SECRET, "default_branch": "main"}),
                **kw,
            )
        ),
    }
    for label, call in cases.items():
        got = _caught(call)
        check(
            "G",
            f"{label} is a typed failure that does not quote GitHub's value "
            f"({type(got).__name__}: {str(got)[:80]!r})",
            _clean(got),
        )

    entry_cases: tuple[tuple[object, str], ...] = (
        ("not-an-object", "GitHub's own repository-list entry was not a JSON object"),
        ({"default_branch": "main"}, "GitHub's own repository-list entry is missing full_name"),
        (
            {"full_name": "", "default_branch": "main"},
            "GitHub's own repository-list entry is missing full_name",
        ),
        (
            {"full_name": 7, "default_branch": "main"},
            "GitHub's own repository-list entry is missing full_name",
        ),
        (
            {"full_name": "acme/w", "default_branch": ""},
            "GitHub's own repository-list entry is missing default_branch",
        ),
        (
            {"full_name": "acme/w", "default_branch": 7},
            "GitHub's own repository-list entry is missing default_branch",
        ),
    )
    for entry, message in entry_cases:
        got = _caught(
            lambda entry=entry: listing.list_accessible_repositories(
                fetch=_answer({"repositories": [entry]}), **kw
            )
        )
        check(
            "G",
            f"listing: entry {str(entry)[:40]} is refused with {str(got)!r}",
            isinstance(got, GitHubConnectionError) and str(got) == message,
        )
    page = listing.list_accessible_repositories(
        fetch=_answer({"repositories": [{"full_name": "acme/w", "default_branch": "main"}]}), **kw
    )
    check(
        "G",
        f"listing: a real entry still parses ({page!r})"[:160],
        [(r.repository_identity, r.default_branch) for r in page.repositories]
        == [("acme/w", "main")],
    )

    exact = (
        (
            "resolve",
            lambda: refs.resolve_ref_to_commit(
                repository_identity="acme/widgets", ref="main", fetch=_answer({"sha": "z"}), **kw
            ),
            "GitHub's own commit-resolution sha is not a real Git object id",
        ),
        (
            "tree.sha",
            lambda: snapshots.fetch_commit_tree_sha(
                repository_identity="acme/widgets",
                commit_sha=sha1,
                fetch=_answer({"tree": {"sha": "z"}}),
                **kw,
            ),
            "GitHub's own commit object's tree.sha is not a real Git object id",
        ),
    )
    for label, call, message in exact:
        got = _caught(call)
        check("G", f"{label}: the refusal names what was wrong ({got})", str(got) == message)

    branch_cases: tuple[tuple[object, str], ...] = (
        ("not-an-object", "GitHub's own branch-list entry was not a JSON object"),
        ({"commit": {"sha": sha1}}, "GitHub's own branch-list entry is missing name"),
        ({"name": "", "commit": {"sha": sha1}}, "GitHub's own branch-list entry is missing name"),
        ({"name": 7, "commit": {"sha": sha1}}, "GitHub's own branch-list entry is missing name"),
        (
            {"name": "main", "commit": {"sha": ""}},
            "GitHub's own branch-list entry is missing commit.sha",
        ),
        (
            {"name": "main", "commit": {"sha": 7}},
            "GitHub's own branch-list entry is missing commit.sha",
        ),
    )
    for entry, message in branch_cases:
        got = _caught(
            lambda entry=entry: refs.list_branches(
                repository_identity="acme/widgets", fetch=_answer([entry]), **kw
            )
        )
        check(
            "G",
            f"branches: entry {str(entry)[:40]} is refused with {str(got)!r}",
            isinstance(got, GitHubConnectionError) and str(got) == message,
        )

    def raw(body: bytes) -> Any:
        def fetch(*_a: Any, **_k: Any) -> GuardedResponse:
            return GuardedResponse(
                status=200, headers={}, body=body, final_url="https://api.github.com/x"
            )

        return fetch

    commit_cases: tuple[tuple[bytes, str], ...] = (
        (b"{not json", "GitHub's own commit-resolution response was not valid JSON"),
        (b"[1]", "GitHub's own commit-resolution response was not a JSON object"),
        (b"{}", "GitHub's own commit-resolution response is missing sha"),
        (b'{"sha": ""}', "GitHub's own commit-resolution response is missing sha"),
        (b'{"sha": 7}', "GitHub's own commit-resolution response is missing sha"),
    )
    for body, message in commit_cases:
        got = _caught(
            lambda body=body: refs.resolve_ref_to_commit(
                repository_identity="acme/widgets", ref="main", fetch=raw(body), **kw
            )
        )
        check(
            "G",
            f"resolve: {body!r} is refused with {str(got)!r}",
            isinstance(got, GitHubConnectionError) and str(got) == message,
        )

    spaced = snapshots.list_tree_recursive(
        repository_identity="acme/widgets",
        tree_sha=sha1,
        fetch=_answer(
            {"tree": [{"path": "a/ ../b", "type": "blob", "mode": "100644", "sha": sha1}]}
        ),
        **kw,
    )
    check(
        "G",
        "snapshot: only a segment that is exactly '..' is unsafe ('a/ ../b' parses)",
        [e.path for e in spaced[0]] == ["a/ ../b"],
    )

    good_tree = snapshots.list_tree_recursive(
        repository_identity="acme/widgets",
        tree_sha=sha1,
        fetch=_answer(
            {"tree": [{"path": "src/a.py", "type": "blob", "mode": "100644", "sha": sha256}]}
        ),
        **kw,
    )
    check(
        "G",
        f"a real tree with a SHA-256 entry still parses ({len(good_tree[0])} entry)",
        len(good_tree[0]) == 1 and good_tree[0][0].sha == sha256,
    )
    resolved = refs.resolve_ref_to_commit(
        repository_identity="acme/widgets", ref="main", fetch=_answer({"sha": sha1}), **kw
    )
    check(
        "G",
        f"a real commit sha still resolves ({resolved.resolved_commit_sha[:8]}...)",
        resolved.resolved_commit_sha == sha1,
    )

    def raising(exc: BaseException) -> Any:
        def fetch(*_a: Any, **_k: Any) -> Any:
            raise exc

        return fetch

    for broken in (
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        http.client.BadStatusLine(f"Authorization: Bearer {PEER_SECRET}"),
    ):
        got = _caught(
            lambda broken=broken: validate_github_repository_access(
                "acme/widgets", access_mode="read_only", fetch=raising(broken), **kw
            )
        )
        check(
            "G",
            f"validate: {type(broken).__name__} is the typed failure, named by class only "
            f"({str(got)[-60:]!r})",
            _clean(got)
            and got.__cause__ is broken
            and str(got).endswith(
                f"the connection broke before a complete answer ({type(broken).__name__})"
            ),
        )


def part_b() -> None:
    """The outbound guard's socket/TLS text never reaches a typed GitHub failure."""
    leaky = (
        OutboundGuardError(
            "DNS resolution failed for 'api.github.com': [Errno -2] resolver 10.9.8.7 said no"
        ),
        OutboundGuardError(
            "connection to 'api.github.com' failed: [SSL: CERTIFICATE_VERIFY_FAILED] "
            "hostname 'evil.internal.example' doesn't match"
        ),
    )
    kw: dict[str, Any] = {"token": "t", "security_profile": "standard"}
    sites = {
        "list_branches": lambda f: refs.list_branches(
            repository_identity="acme/widgets", fetch=f, **kw
        ),
        "resolve_ref_to_commit": lambda f: refs.resolve_ref_to_commit(
            repository_identity="acme/widgets", ref="main", fetch=f, **kw
        ),
        "list_accessible_repositories": lambda f: listing.list_accessible_repositories(
            fetch=f, **kw
        ),
        "fetch_commit_tree_sha (snapshot _get)": lambda f: snapshots.fetch_commit_tree_sha(
            repository_identity="acme/widgets", commit_sha="a" * 40, fetch=f, **kw
        ),
        "validate_github_repository_access": lambda f: validate_github_repository_access(
            "acme/widgets", access_mode="read_only", fetch=f, **kw
        ),
    }
    for name, call in sites.items():
        for exc in leaky:

            def fetch(*_a: Any, exc: BaseException = exc, **_k: Any) -> Any:
                raise exc

            got = _caught(lambda call=call, fetch=fetch: call(fetch))
            text = str(got)
            check(
                "B",
                f"{name}: the guard's text is not passed through ({text[-60:]!r})",
                isinstance(got, GitHubConnectionError)
                and got.__cause__ is exc
                and text.endswith("the connection failed (OutboundGuardError)")
                and "10.9.8.7" not in text
                and "evil.internal" not in text
                and "SSL" not in text
                and "Errno" not in text,
            )


def main() -> int:
    part_o()
    part_p()
    part_g()
    part_b()
    if FAILURES:
        print(f"{CID} task proof: {len(FAILURES)} failed")
        return 1
    print(f"{CID} task proof: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
