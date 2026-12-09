#!/usr/bin/env python3
"""FTF-H027-P4c-C -- acquisition-stage reads under the project's security profile.

Control-plane ruling (2026-12-02, option A on condition (c) of FTF-H027-P4c-1): each
acquisition-stage resolver reads the project's security profile and, under `zero_egress`, is
refused -- typed, before any DNS lookup or socket -- unless its host is declared in the boundary
manifest (on `source`); with no profile available the answer is the refusal; a declared host is
read through the FTF-H006 guard; a non-zero-egress profile is unchanged.

Against one real local stand-in HTTP server and the real boundary module, for every resolver:

  github_access   validate_github_repository_access
  github_list     list_accessible_repositories
  github_branches list_branches
  github_ref      resolve_ref_to_commit
  github_commit   fetch_commit_tree_sha
  github_tree     list_tree_recursive
  github_capture  capture_github_source_snapshot
  hf_snapshot     resolve_huggingface_snapshot
  hf_artifact     resolve_and_verify_huggingface_artifact
  hf_digest       verify_or_compute_weights_digest (HuggingFaceResolutionInputs)

  zero_egress, host declared on source   -> the stand-in is reached (through H006)
  zero_egress, nothing declared          -> the module's typed refusal, no request, one
                                            refusal event on source, content-free
  zero_egress, declared only on data     -> refused
  zero_egress, no boundary loaded        -> refused
  air_gapped, declared                   -> reached
  standard, no boundary                  -> reached (unchanged)
  standard inside a zero_egress boundary -> refused when undeclared (the boundary is the floor)
  no profile / an unknown profile        -> refused
  configured boundary that does not load -> refused

plus: under a strict profile a declared host's redirect is not followed; the GitHub CRUD layer
passes the project's own `security_profile`; the GitHub routes answer a refusal with 403 and
its code, never as an outage.

Wiring: the GitHub resolvers are live (the mounted GitHub routes, through their CRUD, which
passes `Project.security_profile`); the Hugging Face resolvers and the digest resolver's
Hugging Face branch have no live caller today (model import refuses `huggingface` sources, and
training resolves `private_s3`), so their proof is this suite only.

Criterion ids FTF-H027-P4C-C-<RESOLVER>, FTF-H027-P4C-C-HELPER, FTF-H027-P4C-C-WIRING.
Self-injected faults (FAULTS) must each turn it RED.
Run directly: uv run python3 tests/tasks/test_ftf_h027_p4c_c.py
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import types
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import packages.security.privacy_boundary as pb  # noqa: E402
from packages.security import acquisition_egress  # noqa: E402
from packages.security.outbound_guard import GuardedResponse, OutboundGuardError  # noqa: E402
from packages.security.url_policy import ConnectionPolicy, OutboundPolicyError  # noqa: E402

import app.artifacts.base_model_revision_digest_resolver as digest  # noqa: E402
import app.artifacts.hugging_face_artifact_resolver as hf  # noqa: E402
import app.target_connectors.github_accessible_repository_listing as listing  # noqa: E402
import app.target_connectors.github_app_token_read_only_secret_integration as token_mod  # noqa: E402
import app.target_connectors.github_branch_ref_resolver as branches  # noqa: E402
import app.target_connectors.github_source_snapshot_resolver as snapshot  # noqa: E402
from app.artifacts.artifact_schema import TrainableArtifact  # noqa: E402

FAILURES: list[str] = []
UNDER_MUTATION_GATE = "mutation-gate-pyc" in os.environ.get("PYTHONPYCACHEPREFIX", "")


def check(cid: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{cid}] {description}")


# -- one local stand-in for GitHub and Hugging Face -------------------------------------------

SHA = "a" * 40
TREE = "b" * 40


class _Server:
    requests = 0
    paths: list[str]


def _stand_in() -> tuple[int, _Server]:
    state = _Server()
    state.paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            state.requests += 1
            state.paths.append(self.path)
            path = self.path.split("?", 1)[0]
            if path.startswith("/redir/"):
                self.send_response(302)
                self.send_header("Location", "/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path.endswith("/git/trees/" + TREE):
                body: object = {"sha": TREE, "truncated": False, "tree": []}
            elif "/git/commits/" in path:
                body = {"sha": SHA, "tree": {"sha": TREE}}
            elif "/commits/" in path:
                body = {"sha": SHA}
            elif path.endswith("/branches"):
                body = [{"name": "main", "commit": {"sha": SHA}}]
            elif path.startswith("/installation/repositories"):
                body = {"total_count": 0, "repositories": []}
            elif path.startswith("/api/models/"):
                body = {"sha": SHA, "siblings": [], "config": {}}
            else:  # GET /repos/{owner}/{repo}
                body = {"full_name": "o/r", "private": True, "permissions": {"pull": True}}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], state


PORT, SERVER = _stand_in()
BASE = f"http://127.0.0.1:{PORT}"
EP = {"name": "acq", "scheme": "http", "host": "127.0.0.1", "port": PORT, "network": "127.0.0.1/32"}
POLICY = ConnectionPolicy(
    name="p4cc",
    allowed_schemes=frozenset({"http"}),
    allowed_ports=frozenset({PORT}),
    explicit_private_allowlist=(ipaddress.ip_network("127.0.0.1/32"),),
    allow_redirects=True,
    max_redirects=3,
)


def _boundary(profile: str = "zero_egress", **surfaces_in: list[dict[str, Any]]) -> Any:
    surfaces: dict[str, list[dict[str, Any]]] = {s: [] for s in pb.BOUNDARY_SURFACES}
    surfaces.update(surfaces_in)
    return pb.parse_private_boundary(
        {
            "schema_version": 1,
            "boundary_id": "p4c-c",
            "profile": profile,
            "deployment": {
                "account": "a",
                "cluster": "none",
                "network": "lo",
                "storage": "s",
                "region": "r",
                "operator_identities": ["op"],
            },
            "threat_model_exclusions": [
                "authorized_operator_access",
                "model_memorization",
                "privileged_host_compromise",
                "ciphertext_only_capture",
            ],
            "surfaces": surfaces,
        }
    )


class _ProcessBoundary:
    """Installs `boundary` as the process boundary (None: no boundary configured at all; the
    string "broken": a configured manifest path that does not load)."""

    def __init__(self, boundary: Any) -> None:
        self.boundary = boundary

    def __enter__(self) -> None:
        pb._RUNTIME.clear()
        if self.boundary == "broken":
            os.environ[pb.BOUNDARY_ENV_VAR] = str(ROOT / "no-such-manifest.yaml")
        elif self.boundary is not None:
            os.environ[pb.BOUNDARY_ENV_VAR] = "installed-by-test"
            pb._RUNTIME["boundary"] = self.boundary

    def __exit__(self, *_a: object) -> None:
        os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
        pb._RUNTIME.clear()


def _outcome(call: Callable[[], Any]) -> Any:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 -- the outcome under test
        return exc


def _hf_artifact() -> TrainableArtifact:
    now = datetime.now(UTC)
    artifact = TrainableArtifact(
        organization_id=uuid.uuid4(),
        display_name="p4cc-hf",
        source_type="huggingface",
        source_uri="org/model",
        model_family="tiny",
        base_model_revision=SHA,
        license_id="apache-2.0",
        trust_remote_code_allowed=False,
        status="registered",
    )
    artifact.id = uuid.uuid4()
    artifact.created_at = now
    artifact.updated_at = now
    artifact.license_accepted_by = "reviewer-1"
    artifact.license_accepted_at = now
    return artifact


GH: dict[str, Any] = {"base_url": BASE, "policy": POLICY}
REPO: dict[str, Any] = {**GH, "token": "ghs_test", "repository_identity": "o/r"}

# (criterion, call taking a security profile, the module's refusal class)
RESOLVERS: list[tuple[str, Callable[[Any], Any], type[Exception]]] = [
    (
        "GITHUB_ACCESS",
        lambda p: token_mod.validate_github_repository_access(
            "o/r", access_mode="read_only", token="ghs_test", security_profile=p, **GH
        ),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "GITHUB_LIST",
        lambda p: listing.list_accessible_repositories(token="ghs_test", security_profile=p, **GH),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "GITHUB_BRANCHES",
        lambda p: branches.list_branches(security_profile=p, **REPO),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "GITHUB_REF",
        lambda p: branches.resolve_ref_to_commit(ref="main", security_profile=p, **REPO),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "GITHUB_COMMIT",
        lambda p: snapshot.fetch_commit_tree_sha(commit_sha=SHA, security_profile=p, **REPO),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "GITHUB_TREE",
        lambda p: snapshot.list_tree_recursive(tree_sha=TREE, security_profile=p, **REPO),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "GITHUB_CAPTURE",
        lambda p: snapshot.capture_github_source_snapshot(ref="main", security_profile=p, **REPO),
        token_mod.GitHubDestinationRefusedError,
    ),
    (
        "HF_SNAPSHOT",
        lambda p: hf.resolve_huggingface_snapshot(
            "org/model",
            SHA,
            trust_remote_code_allowed=False,
            base_url=BASE,
            policy=POLICY,
            security_profile=p,
        ),
        hf.HuggingFaceDestinationRefusedError,
    ),
    (
        "HF_ARTIFACT",
        lambda p: hf.resolve_and_verify_huggingface_artifact(
            _hf_artifact(), base_url=BASE, policy=POLICY, security_profile=p
        ),
        hf.HuggingFaceDestinationRefusedError,
    ),
    (
        "HF_DIGEST",
        lambda p: digest.verify_or_compute_weights_digest(
            _hf_artifact(),
            digest.HuggingFaceResolutionInputs(base_url=BASE, policy=POLICY, security_profile=p),
        ),
        hf.HuggingFaceDestinationRefusedError,
    ),
]

# (label, process boundary, profile, refused?)
CASES: list[tuple[str, Any, object, bool]] = [
    ("zero_egress, host declared on source", _boundary(source=[EP]), "zero_egress", False),
    ("zero_egress, nothing declared", _boundary(), "zero_egress", True),
    ("zero_egress, declared only on data", _boundary(data=[EP]), "zero_egress", True),
    ("zero_egress, no boundary loaded", None, "zero_egress", True),
    ("air_gapped, host declared on source", _boundary(source=[EP]), "air_gapped", False),
    ("standard, no boundary", None, "standard", False),
    ("standard inside an undeclared zero_egress boundary", _boundary(), "standard", True),
    (
        "standard inside a zero_egress boundary that declares the host",
        _boundary(source=[EP]),
        "standard",
        False,
    ),
    ("standard under a standard boundary", _boundary("standard"), "standard", False),
    ("no profile", None, None, True),
    ("no profile, host declared", _boundary(source=[EP]), None, True),
    ("an unknown profile", _boundary(source=[EP]), "custom", True),
    ("an upper-case profile name", None, "STANDARD", True),
    ("a padded profile name", None, " standard", True),
    ("an upper-case profile name, host declared", _boundary(source=[EP]), "STANDARD", True),
    ("a profile that is not a string", _boundary(source=[EP]), 1, True),
    ("standard, a configured boundary that does not load", "broken", "standard", True),
]


def test_resolvers() -> None:
    for name, call, refusal in RESOLVERS:
        cid = f"FTF-H027-P4C-C-{name}"
        for label, boundary, profile, refused in CASES:
            before = SERVER.requests
            with _ProcessBoundary(boundary):
                events_before = len(pb.refusal_events())
                out = _outcome(partial(call, profile))
                events = pb.refusal_events()[events_before:]
            reached = SERVER.requests - before
            if refused:
                check(
                    cid,
                    f"{label}: the module's typed refusal, before any request, content-free, one "
                    f"refusal event on source ({out!r}, {reached} request(s), {events})",
                    type(out) is refusal
                    and isinstance(out, acquisition_egress.AcquisitionDestinationRefusedError)
                    and str(out) == acquisition_egress.ACQUISITION_REFUSAL_MESSAGE
                    and getattr(out, "code", None) == "acquisition_destination_refused"
                    and reached == 0
                    # FTF-H027-P3c-2: a manifest that does not load is first recorded where
                    # it is loaded (`boundary_manifest_invalid`), then the module's refusal.
                    and events
                    == (("unknown", "boundary_manifest_invalid"),) * (boundary == "broken")
                    + (("source", "acquisition_destination_refused"),),
                )
            else:
                check(
                    cid,
                    f"{label}: read through the H006 guard, never refused ({out!r}, {reached} "
                    f"request(s), {events})",
                    not isinstance(out, acquisition_egress.AcquisitionDestinationRefusedError)
                    and reached >= 1
                    and events == (),
                )


def test_helper() -> None:
    cid = "FTF-H027-P4C-C-HELPER"
    seen: list[ConnectionPolicy] = []

    def recording(url: str, policy: ConnectionPolicy, **kwargs: Any) -> str:
        seen.append(policy)
        return url

    for label, boundary, profile, follows in (
        ("standard", None, "standard", True),
        ("zero_egress, declared", _boundary(source=[EP]), "zero_egress", False),
        ("air_gapped, declared", _boundary(source=[EP]), "air_gapped", False),
        (
            "standard inside a declaring zero_egress boundary",
            _boundary(source=[EP]),
            "standard",
            False,
        ),
    ):
        seen.clear()
        before = SERVER.requests
        with _ProcessBoundary(boundary):
            fetch = acquisition_egress.acquisition_fetch(
                recording, profile, token_mod.GitHubDestinationRefusedError, None
            )
            out = _outcome(partial(fetch, f"{BASE}/x", POLICY, timeout=1.0))
        if follows:
            check(
                cid,
                f"{label}: the resolver's own fetch runs under its own policy ({out!r})",
                out == f"{BASE}/x" and seen == [POLICY],
            )
        else:
            # FTF-H027-P4c-C-F1: a strict read of a declared endpoint goes through the boundary
            # itself -- never through the resolver's own transport.
            check(
                cid,
                f"{label}: read through the boundary, never the resolver's own fetch "
                f"({out!r}, {SERVER.requests - before})",
                seen == []
                and getattr(out, "status", None) == 200
                and SERVER.requests - before == 1,
            )
    # The live routes pass no policy, so the resolvers use their public defaults, which refuse
    # a private address: under a strict profile the declared endpoint's own policy is what lets
    # a declared private mirror be read at all (never a 502 that looks like an outage).
    for label, boundary, profile, reached_expected in (
        ("zero_egress, declared, default policy", _boundary(source=[EP]), "zero_egress", True),
        ("standard, no boundary, default policy", None, "standard", False),
    ):
        before = SERVER.requests
        with _ProcessBoundary(boundary):
            gh = _outcome(
                partial(
                    listing.list_accessible_repositories,
                    token="ghs_test",
                    base_url=BASE,
                    security_profile=profile,
                )
            )
            hf_out = _outcome(
                partial(
                    hf.resolve_huggingface_snapshot,
                    "org/model",
                    SHA,
                    trust_remote_code_allowed=False,
                    base_url=BASE,
                    security_profile=profile,
                )
            )
        reached = SERVER.requests - before
        check(
            cid,
            f"{label}: the private stand-in is {'read' if reached_expected else 'refused by H006'} "
            f"({gh!r}, {hf_out!r}, {reached})",
            (reached >= 2 and isinstance(gh, listing.GitHubRepositoryPage))
            if reached_expected
            else (reached == 0 and type(gh) is OutboundPolicyError),
        )
    # The live capture route passes no policy either; its sub-resolvers must default their own
    # (reviewer RETURN on F1: a defaulted public policy passed down was taken as explicit).
    for label, boundary, profile, captured in (
        ("zero_egress, declared, no policy", _boundary(source=[EP]), "zero_egress", True),
        ("standard, no boundary, no policy", None, "standard", False),
    ):
        before = SERVER.requests
        with _ProcessBoundary(boundary):
            cap = _outcome(
                partial(
                    snapshot.capture_github_source_snapshot,
                    token="ghs_test",
                    repository_identity="o/r",
                    ref="main",
                    base_url=BASE,
                    security_profile=profile,
                )
            )
        reached = SERVER.requests - before
        check(
            cid,
            f"source capture, {label}: the declared private stand-in is "
            f"{'captured' if captured else 'refused by H006'} ({cap!r}, {reached})",
            (isinstance(cap, snapshot.GitHubSourceCapture) and reached == 3)
            if captured
            else (reached == 0 and type(cap) is OutboundPolicyError),
        )
    tcp = dict(EP, name="acq-tcp", scheme="tcp")
    seen.clear()
    with _ProcessBoundary(_boundary(source=[tcp])):
        events_before = len(pb.refusal_events())
        fetch = acquisition_egress.acquisition_fetch(
            recording, "zero_egress", token_mod.GitHubDestinationRefusedError, None
        )
        out = _outcome(partial(fetch, f"tcp://127.0.0.1:{PORT}", POLICY))
        events = pb.refusal_events()[events_before:]
    check(
        cid,
        f"a tcp endpoint declared on source carries no read: the typed refusal, recorded "
        f"({out!r}, {events})",
        type(out) is token_mod.GitHubDestinationRefusedError
        and seen == []
        and events == (("source", "acquisition_destination_refused"),),
    )
    for label, boundary, profile, expected in (
        ("standard", None, "standard", "standard"),
        ("zero_egress declared", _boundary(source=[EP]), "zero_egress", "zero_egress"),
        ("air_gapped declared", _boundary(source=[EP]), "air_gapped", "air_gapped"),
        ("standard floored by the boundary", _boundary(source=[EP]), "standard", "zero_egress"),
        (
            "standard floored by an air_gapped boundary",
            _boundary("air_gapped", source=[EP]),
            "standard",
            "air_gapped",
        ),
        (
            "zero_egress under a standard boundary",
            _boundary("standard", source=[EP]),
            "zero_egress",
            "zero_egress",
        ),
    ):
        with _ProcessBoundary(boundary):
            got = _outcome(
                partial(
                    acquisition_egress.require_acquisition_destination,
                    f"{BASE}/x",
                    profile,
                    token_mod.GitHubDestinationRefusedError,
                )
            )
        check(cid, f"{label}: the effective profile is {expected} ({got!r})", got == expected)
    with _ProcessBoundary(_boundary("standard")):
        got = _outcome(
            lambda: acquisition_egress.require_acquisition_destination(
                f"{BASE}/x", "zero_egress", token_mod.GitHubDestinationRefusedError
            )
        )
    check(
        cid,
        f"zero_egress under a standard boundary, host undeclared: refused ({got!r})",
        type(got) is token_mod.GitHubDestinationRefusedError,
    )
    # A strict profile never follows a redirect, even one to the same declared host.
    before = SERVER.requests
    with _ProcessBoundary(_boundary(source=[EP])):
        out = _outcome(
            lambda: listing.list_accessible_repositories(
                token="ghs_test",
                base_url=f"{BASE}/redir",
                policy=POLICY,
                security_profile="zero_egress",
            )
        )
    check(
        cid,
        f"zero_egress, declared: a redirect is not followed ({out!r}, {SERVER.requests - before})",
        SERVER.requests - before == 1 and isinstance(out, token_mod.GitHubConnectionError),
    )
    before = SERVER.requests
    out = _outcome(
        lambda: listing.list_accessible_repositories(
            token="ghs_test", base_url=f"{BASE}/redir", policy=POLICY, security_profile="standard"
        )
    )
    check(
        cid,
        f"standard: the caller's own redirect policy is unchanged ({SERVER.requests - before})",
        SERVER.requests - before == 2,
    )


def _routes_answer_403(cid: str) -> None:
    """Each mounted GitHub route, over HTTP, answers the refusal its CRUD raises with 403 and
    the refusal's code -- never the 502 of an outage."""
    import contextlib

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.target_connectors.github_branch_ref_routes as branch_routes
    import app.target_connectors.github_repository_listing_routes as listing_routes
    import app.target_connectors.github_source_snapshot_routes as snapshot_routes
    from app.auth.rbac_middleware import AuthenticatedPrincipal, Role

    org, project, connection = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    admin = AuthenticatedPrincipal(issuer="https://issuer.example", subject="admin-1")

    answer: dict[str, object] = {"value": token_mod.GitHubDestinationRefusedError()}

    def refuse(*_a: object, **_k: object) -> Any:
        value = answer["value"]
        if isinstance(value, Exception):
            raise value
        return value

    @contextlib.contextmanager
    def no_session(*_a: object, **_k: object) -> Any:
        yield None

    no_factory: Any = None  # the session is never opened: the CRUD is replaced
    common: dict[str, Any] = {
        "principal_resolver": lambda _request: admin,
        "role_lookup": lambda _i, _s, _o: Role.ORGANIZATION_ADMIN,
    }
    app = FastAPI()
    patched: list[tuple[Any, str, Any]] = []
    for module, names in (
        (listing_routes, ["list_project_accessible_github_repositories"]),
        (branch_routes, ["list_project_github_branches", "resolve_project_github_ref"]),
        (snapshot_routes, ["capture_and_create_github_source_snapshot"]),
    ):
        for name in [*names, "tenant_scoped_session_for"]:
            patched.append((module, name, getattr(module, name)))
            setattr(module, name, no_session if name == "tenant_scoped_session_for" else refuse)
    # The capture route checks the named connection first; that store read is not under test.
    patched.append(
        (
            snapshot_routes,
            "get_target_application_connection",
            snapshot_routes.get_target_application_connection,
        )
    )
    lookup_name = "get_target_application_connection"
    setattr(snapshot_routes, lookup_name, lambda *_a, **_k: None)
    try:
        app.include_router(
            listing_routes.build_github_repository_listing_router(no_factory, **common)
        )
        app.include_router(branch_routes.build_github_branch_ref_router(no_factory, **common))
        app.include_router(
            snapshot_routes.build_github_source_snapshot_router(no_factory, **common)
        )
        client = TestClient(app)
        base = f"/api/v1/organizations/{org}/projects/{project}/target-connections"
        body = {
            "credential": "ghs_test",
            "repository_identity": "o/r",
            "ref": "main",
            "target_application_connection_id": str(connection),
        }
        for label, path in (
            ("repository listing", f"{base}/github-repositories"),
            ("branch listing", f"{base}/github-branches"),
            ("ref resolution", f"{base}/github-resolve-ref"),
            ("source capture", f"{base}/{connection}/github-source-snapshot"),
        ):
            response = client.post(path, json=body)
            check(
                cid,
                f"{label} route: a refusal is 403 with its code, never an outage "
                f"({response.status_code}, {response.text[:120]})",
                response.status_code == 403
                and response.json().get("detail") == "acquisition_destination_refused",
            )
        # Every other outcome each route maps, so the refusal's place in the chain is pinned.
        repo_page = listing.GitHubRepositoryPage(
            repositories=(), page=1, per_page=30, has_next_page=False
        )
        branch_page = branches.GitHubBranchPage(
            branches=(), page=1, per_page=30, has_next_page=False
        )
        resolved = branches.GitHubResolvedRef(ref="main", resolved_commit_sha=SHA)
        github_outcomes: list[tuple[object, int]] = [
            (token_mod.GitHubCredentialRevokedError("revoked"), 401),
            (token_mod.GitHubRateLimitExceededError("limited"), 429),
            (token_mod.GitHubConnectionError("down"), 502),
        ]
        table: list[tuple[str, str, list[tuple[object, int]]]] = [
            (
                "repository listing",
                f"{base}/github-repositories",
                [
                    (listing_routes.ProjectNotFoundError("missing"), 404),
                    (listing.InvalidPaginationError("bad page"), 400),
                    *github_outcomes,
                    (repo_page, 200),
                ],
            ),
            (
                "branch listing",
                f"{base}/github-branches",
                [
                    (branch_routes.ProjectNotFoundError("missing"), 404),
                    (branches.InvalidPaginationError("bad page"), 400),
                    (branches.InvalidRepositoryIdentityError("bad repo"), 400),
                    (token_mod.GitHubRepositoryAccessDeniedError("denied"), 404),
                    *github_outcomes,
                    (branch_page, 200),
                ],
            ),
            (
                "ref resolution",
                f"{base}/github-resolve-ref",
                [
                    (branch_routes.ProjectNotFoundError("missing"), 404),
                    (branch_routes.TargetApplicationConnectionNotFoundError("missing"), 404),
                    (branch_routes.TargetApplicationConnectionStateError("revoked"), 409),
                    (branches.InvalidRefError("bad ref"), 400),
                    (branches.InvalidRepositoryIdentityError("bad repo"), 400),
                    (token_mod.GitHubRepositoryAccessDeniedError("denied"), 404),
                    *github_outcomes,
                    (resolved, 200),
                ],
            ),
        ]
        for label, path, outcomes in table:
            for value, status in outcomes:
                answer["value"] = value
                response = client.post(path, json=body)
                check(
                    cid,
                    f"{label} route: {type(value).__name__} is HTTP {status} "
                    f"({response.status_code})",
                    response.status_code == status,
                )
    finally:
        for module, name, original in patched:
            setattr(module, name, original)


def test_declared_containment() -> None:
    """FTF-H027-P4c-C-F1 (certifier RETURN): under a strict profile a declared `source` name
    is read through the boundary, so the declared network contains it. A public answer (DNS
    rebinding of the declared name) and a mixed answer are refused before any socket; an
    in-network answer dials the pinned address only; a redirect is not followed. For every
    caller of the check: GitHub, Hugging Face and the base-model digest resolver."""
    import unittest.mock

    cid = "FTF-H027-P4C-C-CONTAINMENT"
    name = "mirror.test"
    mirror = {
        "name": "mirror",
        "scheme": "http",
        "host": name,
        "port": PORT,
        "network": "127.0.0.0/8",
    }
    answers: dict[str, list[str]] = {"value": []}
    dialled: list[tuple[str, int]] = []
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.create_connection

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == name:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
                for ip in answers["value"]
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        dialled.append(address)
        return real_connect(address, *args, **kwargs)

    base = f"http://{name}:{PORT}"
    callers: list[tuple[str, Callable[[str], Any], type[Exception]]] = [
        (
            "GitHub listing",
            lambda b: listing.list_accessible_repositories(
                token="ghs_test", base_url=b, policy=POLICY, security_profile="zero_egress"
            ),
            token_mod.GitHubDestinationRefusedError,
        ),
        (
            "Hugging Face snapshot",
            lambda b: hf.resolve_huggingface_snapshot(
                "org/model",
                SHA,
                trust_remote_code_allowed=False,
                base_url=b,
                policy=POLICY,
                security_profile="zero_egress",
            ),
            hf.HuggingFaceDestinationRefusedError,
        ),
        (
            "base-model digest",
            lambda b: digest.verify_or_compute_weights_digest(
                _hf_artifact(),
                digest.HuggingFaceResolutionInputs(
                    base_url=b, policy=POLICY, security_profile="zero_egress"
                ),
            ),
            hf.HuggingFaceDestinationRefusedError,
        ),
    ]
    with (
        unittest.mock.patch("socket.getaddrinfo", getaddrinfo),
        unittest.mock.patch("socket.create_connection", create_connection),
        _ProcessBoundary(_boundary(source=[mirror])),
    ):
        for label, call, refusal in callers:
            for case, ips in (
                ("a public answer", ["140.82.112.3"]),
                ("a mixed answer", ["127.0.0.1", "140.82.112.3"]),
            ):
                answers["value"] = ips
                dialled.clear()
                before = SERVER.requests
                events_before = len(pb.refusal_events())
                out = _outcome(partial(call, base))
                events = pb.refusal_events()[events_before:]
                check(
                    cid,
                    f"{label}, the declared name gives {case} ({ips}): refused, no socket opened "
                    f"({out!r}, {dialled}, {events})",
                    type(out) is refusal
                    and dialled == []
                    and SERVER.requests == before
                    and len(events) == 1
                    and events[0][0] == "source",
                )
            answers["value"] = ["127.0.0.1"]
            dialled.clear()
            before = SERVER.requests
            out = _outcome(partial(call, base))
            check(
                cid,
                f"{label}, an in-network answer: dials the pinned address only "
                f"({out!r}, {dialled})",
                not isinstance(out, acquisition_egress.AcquisitionDestinationRefusedError)
                and bool(dialled)
                and all(a == ("127.0.0.1", PORT) for a in dialled)
                and SERVER.requests > before,
            )
        # Control-plane ruling (b): a policy the caller passes EXPLICITLY still intersects --
        # it can tighten a declared read, never widen it past the declared network.
        # The GitHub default (https on 443 only): refused on its URL shape.
        github_default = token_mod.default_github_connector_policy()
        # http on the mirror's port, no private range: refused on the pinned address.
        public_only = ConnectionPolicy(
            name="p4cc-public-only",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({PORT}),
        )
        permissive = ConnectionPolicy(
            name="p4cc-permissive",
            allowed_schemes=frozenset({"http"}),
            allowed_ports=frozenset({PORT}),
            explicit_private_allowlist=(
                ipaddress.ip_network("127.0.0.0/8"),
                ipaddress.ip_network("10.0.0.0/8"),
            ),
        )
        explicit: list[tuple[str, Callable[[ConnectionPolicy], Any], type[Exception]]] = [
            (
                "GitHub listing",
                lambda p: listing.list_accessible_repositories(
                    token="ghs_test", base_url=base, policy=p, security_profile="zero_egress"
                ),
                token_mod.GitHubDestinationRefusedError,
            ),
            (
                "Hugging Face snapshot",
                lambda p: hf.resolve_huggingface_snapshot(
                    "org/model",
                    SHA,
                    trust_remote_code_allowed=False,
                    base_url=base,
                    policy=p,
                    security_profile="zero_egress",
                ),
                hf.HuggingFaceDestinationRefusedError,
            ),
            # Control-plane advisory A1 (P4c-C certification): the composed sub-resolvers
            # tighten too when called directly with an explicit policy.
            (
                "GitHub commit tree",
                lambda p: snapshot.fetch_commit_tree_sha(
                    token="ghs_test",
                    repository_identity="o/r",
                    commit_sha=SHA,
                    base_url=base,
                    policy=p,
                    security_profile="zero_egress",
                ),
                token_mod.GitHubDestinationRefusedError,
            ),
            (
                "GitHub tree listing",
                lambda p: snapshot.list_tree_recursive(
                    token="ghs_test",
                    repository_identity="o/r",
                    tree_sha=TREE,
                    base_url=base,
                    policy=p,
                    security_profile="zero_egress",
                ),
                token_mod.GitHubDestinationRefusedError,
            ),
            (
                "base-model digest",
                lambda p: digest.verify_or_compute_weights_digest(
                    _hf_artifact(),
                    digest.HuggingFaceResolutionInputs(
                        base_url=base, policy=p, security_profile="zero_egress"
                    ),
                ),
                hf.HuggingFaceDestinationRefusedError,
            ),
        ]
        for label, call_with, refusal in explicit:
            for case, policy, ips in (
                (
                    "an explicit https-only policy, an in-network answer",
                    github_default,
                    ["127.0.0.1"],
                ),
                (
                    "an explicit public-only policy, an in-network answer",
                    public_only,
                    ["127.0.0.1"],
                ),
                (
                    "an explicit policy admitting 10/8, an answer outside the declared network",
                    permissive,
                    ["10.1.2.3"],
                ),
            ):
                answers["value"] = ips
                dialled.clear()
                before = SERVER.requests
                events_before = len(pb.refusal_events())
                out = _outcome(partial(call_with, policy))
                events = pb.refusal_events()[events_before:]
                check(
                    cid,
                    f"{label}, {case}: the module's typed refusal, no socket opened "
                    f"({out!r}, {dialled}, {events})",
                    type(out) is refusal
                    and dialled == []
                    and SERVER.requests == before
                    and len(events) == 1
                    and events[0][0] == "source",
                )
        answers["value"] = ["127.0.0.1"]
        before = SERVER.requests
        out = _outcome(partial(callers[0][1], f"{base}/redir"))
    check(
        cid,
        f"a redirect from the declared mirror is not followed ({out!r}, "
        f"{SERVER.requests - before} request)",
        SERVER.requests - before == 1 and isinstance(out, token_mod.GitHubConnectionError),
    )


def test_wiring() -> None:
    """The GitHub CRUD layer reads the project's own profile and passes it to every resolver
    call; the routes answer a refusal with 403 and the refusal's code, ahead of the outage
    mapping; the profile parameter's default is the refusal (None)."""
    import inspect

    cid = "FTF-H027-P4C-C-WIRING"
    crud = ROOT / "apps" / "api" / "app" / "target_connectors"
    for name, calls in (
        ("github_repository_listing_crud.py", ["list_accessible_repositories"]),
        ("github_branch_ref_crud.py", ["list_branches", "resolve_ref_to_commit"]),
        ("github_source_snapshot_crud.py", ["capture_github_source_snapshot"]),
    ):
        text = (crud / name).read_text(encoding="utf-8")
        read = text.count(
            "security_profile = get_project(session, context, project_id).security_profile"
        )
        check(
            cid,
            f"{name}: reads the project's own profile once per entry ({read})",
            read == len(calls),
        )
        for call in calls:
            body = text[text.index(f"= {call}(") :]
            body = body[: body.index(")")]
            check(
                cid,
                f"{name}: {call} receives the project's profile",
                "security_profile=security_profile" in body,
            )
    _routes_answer_403(cid)
    for fn in (
        token_mod.validate_github_repository_access,
        listing.list_accessible_repositories,
        branches.list_branches,
        branches.resolve_ref_to_commit,
        snapshot.fetch_commit_tree_sha,
        snapshot.list_tree_recursive,
        snapshot.capture_github_source_snapshot,
        hf.resolve_huggingface_snapshot,
        hf.resolve_and_verify_huggingface_artifact,
    ):
        default = inspect.signature(fn).parameters["security_profile"].default
        check(cid, f"{fn.__name__}: no profile passed means none known (None)", default is None)
    check(
        cid,
        "HuggingFaceResolutionInputs: no profile known by default, and no transport of its own",
        digest.HuggingFaceResolutionInputs().security_profile is None
        and digest.HuggingFaceResolutionInputs().fetch is None,
    )


# -- the touched functions' own contract branches ------------------------------------------
#
# `scripts/mutation_gate.py` judges every function this slice touches. The pre-existing
# branches of those functions (status, shape and budget checks; the CRUD's audit-then-re-raise;
# the routes' status mapping) are pinned here with scripted replies, under a `standard` profile.


def _reply(body: object, status: int = 200) -> GuardedResponse:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return GuardedResponse(status=status, headers={}, body=data, final_url=BASE)


def _scripted(table: Mapping[str, object]) -> tuple[Callable[..., GuardedResponse], list[str]]:
    """A fetch answering by the first URL fragment that matches (an exception is raised)."""
    sent: list[str] = []

    def fetch(url: str, policy: Any, **kwargs: Any) -> GuardedResponse:
        sent.append(url)
        for fragment, answer in table.items():
            if fragment in url:
                if isinstance(answer, Exception):
                    raise answer
                assert isinstance(answer, GuardedResponse)
                return answer
        raise AssertionError(f"unscripted {url}")

    return fetch, sent


REVISION = "b" * 40


def _hf(table: Mapping[str, object], repo: str = "org/model") -> tuple[Any, list[str]]:
    fetch, sent = _scripted(table)
    out = _outcome(
        partial(
            hf.resolve_huggingface_snapshot,
            repo,
            REVISION,
            trust_remote_code_allowed=False,
            base_url=BASE,
            policy=POLICY,
            fetch=fetch,
            security_profile="standard",
        )
    )
    return out, sent


def _revision(*names: object, **extra: object) -> GuardedResponse:
    siblings = [n if isinstance(n, dict) else {"rfilename": n} for n in names]
    return _reply({"sha": SHA, "siblings": siblings, "config": {}, **extra})


def test_hugging_face_contracts() -> None:
    cid = "FTF-H027-P4C-C-HF_SNAPSHOT"
    ok = {"/api/models/": _revision("config.json"), "/resolve/": _reply(b"{}")}

    out, sent = _hf(ok, repo="not a repository id")
    check(
        cid,
        f"an invalid repository id is refused before any request ({out!r})",
        type(out) is hf.HuggingFaceResolutionError and sent == [],
    )
    out, _sent = _hf({"/api/models/": OutboundGuardError("down")})
    check(
        cid,
        f"an unreachable revision endpoint is the module's error ({out!r})",
        type(out) is hf.HuggingFaceResolutionError and "could not reach" in str(out),
    )
    out, _sent = _hf({"/api/models/": _reply({"error": "boom"}, status=500)})
    check(
        cid,
        f"a non-200 revision answer is named ({out!r})",
        type(out) is hf.HuggingFaceResolutionError and "unexpected HTTP 500" in str(out),
    )
    for sha in (5, ""):
        out, _sent = _hf({"/api/models/": _reply({"sha": sha, "siblings": []})})
        check(
            cid,
            f"a revision answer without a real sha ({sha!r}) is refused ({out!r})",
            type(out) is hf.HuggingFaceResolutionError and "missing a real commit sha" in str(out),
        )
    odd = _revision(
        {"rfilename": 5}, {"rfilename": "config.json", "lfs": {"sha256": 5}}, gated=True
    )
    out, _sent = _hf({"/api/models/": odd, "/resolve/": _reply(b"{}")})
    check(
        cid,
        f"a sibling without a string name and a non-string declared digest are ignored, and "
        f"the result carries the request's own identity ({out!r})",
        isinstance(out, hf.HuggingFaceResolutionResult)
        and out.repo_id == "org/model"
        and out.requested_revision == REVISION
        and out.resolved_commit_sha == SHA
        and out.gated is True
        and [f.filename for f in out.files] == ["config.json"],
    )
    out, _sent = _hf(
        {"/api/models/": _revision("config.json"), "/resolve/": OutboundGuardError("down")}
    )
    check(
        cid,
        f"an unreachable file download is the module's error ({out!r})",
        type(out) is hf.HuggingFaceResolutionError and "could not download" in str(out),
    )
    out, _sent = _hf({"/api/models/": _revision("config.json"), "/resolve/": _reply(b"", 404)})
    check(
        cid,
        f"a non-200 file answer is named ({out!r})",
        type(out) is hf.HuggingFaceResolutionError and "unexpected HTTP 404" in str(out),
    )
    saved = (hf.MAX_ACQUIRED_FILES, hf.MAX_TOTAL_ACQUIRED_BYTES)
    try:
        hf.MAX_ACQUIRED_FILES = 2
        two = {"/api/models/": _revision("a.json", "b.json"), "/resolve/": _reply(b"12345")}
        three = {
            "/api/models/": _revision("a.json", "b.json", "c.json"),
            "/resolve/": _reply(b"12345"),
        }
        at, _s = _hf(two)
        over, _s = _hf(three)
        check(
            cid,
            f"the file budget admits exactly its limit and refuses one more ({at!r}, {over!r})",
            isinstance(at, hf.HuggingFaceResolutionResult)
            and type(over) is hf.AcquisitionBudgetExceededError,
        )
        hf.MAX_ACQUIRED_FILES = saved[0]
        hf.MAX_TOTAL_ACQUIRED_BYTES = 10
        at, _s = _hf(two)
        hf.MAX_TOTAL_ACQUIRED_BYTES = 9
        over, _s = _hf(two)
        check(
            cid,
            f"the byte budget admits exactly its limit and refuses one byte more "
            f"({at!r}, {over!r})",
            isinstance(at, hf.HuggingFaceResolutionResult)
            and type(over) is hf.AcquisitionBudgetExceededError,
        )
    finally:
        hf.MAX_ACQUIRED_FILES, hf.MAX_TOTAL_ACQUIRED_BYTES = saved

    cid = "FTF-H027-P4C-C-HF_ARTIFACT"
    for source_type in ("private_s3", "HUGGINGFACE"):
        artifact = _hf_artifact()
        artifact.source_type = source_type
        fetch, sent = _scripted(ok)
        out = _outcome(
            partial(
                hf.resolve_and_verify_huggingface_artifact,
                artifact,
                base_url=BASE,
                policy=POLICY,
                fetch=fetch,
                security_profile="standard",
            )
        )
        check(
            cid,
            f"an artifact whose source type is {source_type!r} is refused before any request "
            f"({out!r})",
            type(out) is hf.HuggingFaceResolutionError and sent == [],
        )

    cid = "FTF-H027-P4C-C-HF_DIGEST"
    wrong = digest.LocalFilesystemResolutionInputs(approved_root=ROOT / "no-such-root")
    for source_type, expected in (
        ("huggingface", digest.BaseModelDigestResolutionError),
        ("private_s3", digest.BaseModelDigestResolutionError),
        ("HUGGINGFACE", digest.UnsupportedSourceTypeError),
        ("PRIVATE_S3", digest.UnsupportedSourceTypeError),
        ("LOCAL_FILESYSTEM", digest.UnsupportedSourceTypeError),
    ):
        artifact = _hf_artifact()
        artifact.source_type = source_type
        out = _outcome(partial(digest.compute_candidate_weights_digest, artifact, wrong))
        check(
            cid,
            f"source type {source_type!r} with local-filesystem inputs: {expected.__name__} "
            f"({out!r})",
            type(out) is expected,
        )


def test_github_contracts() -> None:
    down = {"": OutboundGuardError("down")}
    for name, call in (
        (
            "GITHUB_ACCESS",
            lambda f: token_mod.validate_github_repository_access(
                "o/r",
                access_mode="read_only",
                token="ghs_test",
                fetch=f,
                security_profile="standard",
                **GH,
            ),
        ),
        (
            "GITHUB_LIST",
            lambda f: listing.list_accessible_repositories(
                token="ghs_test", fetch=f, security_profile="standard", **GH
            ),
        ),
        (
            "GITHUB_BRANCHES",
            lambda f: branches.list_branches(fetch=f, security_profile="standard", **REPO),
        ),
        (
            "GITHUB_REF",
            lambda f: branches.resolve_ref_to_commit(
                ref="main", fetch=f, security_profile="standard", **REPO
            ),
        ),
    ):
        fetch, _sent = _scripted(down)
        out = _outcome(partial(call, fetch))
        check(
            f"FTF-H027-P4C-C-{name}",
            f"an unreachable GitHub is the module's own connection error ({out!r})",
            type(out) is token_mod.GitHubConnectionError and "could not reach GitHub" in str(out),
        )

    fetch, _sent = _scripted({"/repos/": _reply({"full_name": "o/r", "default_branch": ""})})
    out = _outcome(
        partial(
            token_mod.validate_github_repository_access,
            "o/r",
            access_mode="read_only",
            token="ghs_test",
            fetch=fetch,
            security_profile="standard",
            **GH,
        )
    )
    check(
        "FTF-H027-P4C-C-GITHUB_ACCESS",
        f"a repository answer with an empty default branch is refused ({out!r})",
        type(out) is token_mod.GitHubConnectionError and "default_branch" in str(out),
    )

    cid = "FTF-H027-P4C-C-GITHUB_COMMIT"
    for label, body, expected, message in (
        ("not JSON", b"{not json", token_mod.GitHubConnectionError, "not valid JSON"),
        ("an empty tree sha", {"tree": {"sha": ""}}, snapshot.MissingCommitTreeError, "tree.sha"),
    ):
        fetch, _sent = _scripted({"/git/commits/": _reply(body)})
        out = _outcome(
            partial(
                snapshot.fetch_commit_tree_sha,
                commit_sha=SHA,
                fetch=fetch,
                security_profile="standard",
                **REPO,
            )
        )
        check(
            cid,
            f"a commit object that is {label} is refused ({out!r})",
            type(out) is expected and message in str(out),
        )
    cid = "FTF-H027-P4C-C-GITHUB_TREE"
    tree_cases: list[tuple[str, object, str]] = [
        ("not JSON", b"{not json", "not valid JSON"),
        ("not an object", [], "not a JSON object"),
        ("missing its tree array", {"tree": {}}, "missing a real tree array"),
        ("an entry that is not an object", {"tree": [5]}, "tree entry was not a JSON object"),
        (
            "an entry with an empty path",
            {"tree": [{"path": "", "type": "blob", "mode": "100644", "sha": SHA}]},
            "missing a real path",
        ),
        (
            "an entry with an empty mode",
            {"tree": [{"path": "a", "type": "blob", "mode": "", "sha": SHA}]},
            "missing a real mode",
        ),
        (
            "an entry with a numeric mode",
            {"tree": [{"path": "a", "type": "blob", "mode": 100644, "sha": SHA}]},
            "missing a real mode",
        ),
        (
            "an entry with a numeric sha",
            {"tree": [{"path": "a", "type": "blob", "mode": "100644", "sha": 5}]},
            "missing a real sha",
        ),
        (
            "an entry with a text size",
            {"tree": [{"path": "a", "type": "blob", "mode": "100644", "sha": SHA, "size": "1"}]},
            "non-integer size",
        ),
        (
            "an entry of type 'Commit'",
            {"tree": [{"path": "lib", "type": "Commit", "mode": "160000", "sha": SHA}]},
            "unexpected type",
        ),
        (
            "an entry of type ' blob'",
            {"tree": [{"path": "a", "type": " blob", "mode": "100644", "sha": SHA}]},
            "unexpected type",
        ),
    ]
    for label, tree_body, message in tree_cases:
        fetch, _sent = _scripted({"/git/trees/": _reply(tree_body)})
        out = _outcome(
            partial(
                snapshot.list_tree_recursive,
                tree_sha=TREE,
                fetch=fetch,
                security_profile="standard",
                **REPO,
            )
        )
        check(
            cid,
            f"a tree listing that is {label} is refused ({out!r})",
            type(out) is token_mod.GitHubConnectionError and message in str(out),
        )
    cid = "FTF-H027-P4C-C-GITHUB_CAPTURE"
    tree = {
        "sha": TREE,
        "truncated": False,
        "tree": [
            {"path": ".GitAttributes", "type": "blob", "mode": "100644", "sha": SHA, "size": 1},
            {"path": "lib", "type": "commit", "mode": "160000", "sha": SHA},
        ],
    }
    fetch, sent = _scripted(
        {
            "/commits/main": _reply({"sha": SHA}),
            "/git/commits/": _reply({"sha": SHA, "tree": {"sha": TREE}}),
            "/git/trees/": _reply(tree),
        }
    )
    out = _outcome(
        partial(
            snapshot.capture_github_source_snapshot,
            ref="main",
            fetch=fetch,
            security_profile="standard",
            **REPO,
        )
    )
    check(
        cid,
        f"a capture reads `.gitattributes` only by its exact name and lists submodules "
        f"({out!r}, {len(sent)} requests)",
        isinstance(out, snapshot.GitHubSourceCapture)
        and out.submodule_paths == ("lib",)
        and out.lfs_tracked_paths == ()
        and len(sent) == 3,
    )


def test_crud_contracts() -> None:
    """Each GitHub CRUD entry returns the resolver's result, and on a GitHub error writes its
    audit row, commits it and re-raises the same error."""
    import unittest.mock

    import app.target_connectors.github_branch_ref_crud as branch_crud
    import app.target_connectors.github_repository_listing_crud as listing_crud
    import app.target_connectors.github_source_snapshot_crud as snapshot_crud

    cid = "FTF-H027-P4C-C-WIRING"
    project = types.SimpleNamespace(security_profile="standard")
    context = types.SimpleNamespace(organization_id=uuid.uuid4())
    page = listing.GitHubRepositoryPage(repositories=(), page=1, per_page=30, has_next_page=False)
    for module, entry, resolver, kwargs, result in (
        (
            listing_crud,
            "list_project_accessible_github_repositories",
            "list_accessible_repositories",
            {"page": 1, "per_page": 30},
            page,
        ),
        (
            branch_crud,
            "list_project_github_branches",
            "list_branches",
            {"repository_identity": "o/r", "page": 1, "per_page": 30},
            branches.GitHubBranchPage(branches=(), page=1, per_page=30, has_next_page=False),
        ),
        (
            snapshot_crud,
            "capture_and_create_github_source_snapshot",
            "capture_github_source_snapshot",
            {"connection_id": uuid.uuid4(), "repository_identity": "o/r", "ref": "main"},
            page,
        ),
    ):
        for answer in (result, token_mod.GitHubConnectionError("down")):
            audits: list[dict[str, Any]] = []

            def resolve(*_a: object, answer: object = answer, **_k: object) -> object:
                if isinstance(answer, Exception):
                    raise answer
                return answer

            session = unittest.mock.MagicMock()
            patches = {
                "_authorize_project_or_raise": lambda *_a, **_k: None,
                "get_project": lambda *_a, **_k: project,
                resolver: resolve,
                "write_audit_event": lambda *_a, sink=audits, **k: sink.append(k),
            }
            if hasattr(module, "get_target_application_connection"):
                patches["get_target_application_connection"] = lambda *_a, **_k: None
            with contextlib.ExitStack() as stack:
                for name, value in patches.items():
                    stack.enter_context(unittest.mock.patch.object(module, name, value))
                connection = kwargs.get("connection_id")
                args: tuple[Any, ...] = (session, context, uuid.uuid4())
                rest = {k: v for k, v in kwargs.items() if k != "connection_id"}
                if connection is not None:
                    args = (*args, connection)
                actor = module.ActorInfo(actor_type="user", actor_id="u", request_id="r")
                out = _outcome(
                    partial(getattr(module, entry), *args, credential="t", actor=actor, **rest)
                )
            if isinstance(answer, Exception):
                check(
                    cid,
                    f"{entry}: a GitHub error is audited, committed and re-raised ({out!r})",
                    out is answer
                    and len(audits) == 1
                    and audits[0]["details"]["reason"] == "GitHubConnectionError"
                    and session.commit.called,
                )
            # The capture CRUD's success path (it stores a snapshot) is proven against real
            # Postgres in tests/integration/test_ftf_h027_p4c_c_project_profile.py.
            elif module is not snapshot_crud:
                check(
                    cid,
                    f"{entry}: returns the resolver's own result ({out!r})",
                    out is answer,
                )


# -- self-injected faults -----------------------------------------------------------------------

HELPER = ROOT / "packages" / "security" / "acquisition_egress.py"
BOUNDARY = ROOT / "packages" / "security" / "privacy_boundary.py"
TOKEN = (
    ROOT
    / "apps"
    / "api"
    / "app"
    / "target_connectors"
    / "github_app_token_read_only_secret_integration.py"
)
LISTING = (
    ROOT / "apps" / "api" / "app" / "target_connectors" / "github_accessible_repository_listing.py"
)
BRANCHES = ROOT / "apps" / "api" / "app" / "target_connectors" / "github_branch_ref_resolver.py"
SNAPSHOT = (
    ROOT / "apps" / "api" / "app" / "target_connectors" / "github_source_snapshot_resolver.py"
)
HF = ROOT / "apps" / "api" / "app" / "artifacts" / "hugging_face_artifact_resolver.py"
DIGEST = ROOT / "apps" / "api" / "app" / "artifacts" / "base_model_revision_digest_resolver.py"
LISTING_CRUD = (
    ROOT / "apps" / "api" / "app" / "target_connectors" / "github_repository_listing_crud.py"
)
BRANCH_ROUTES = ROOT / "apps" / "api" / "app" / "target_connectors" / "github_branch_ref_routes.py"
WRAP = r"fetch = acquisition_fetch\(fetch, security_profile, {}, policy\)"

# (file, description, pattern, replacement)
FAULTS: list[tuple[Path, str, str, str]] = [
    (HELPER, "no profile treated as standard", r"else None\n    \)", 'else "standard"\n    )'),
    (
        HELPER,
        "the boundary's floor ignored",
        r"effective = max\(effective, boundary\.profile, key=_RANK\.__getitem__\)",
        "pass",
    ),
    (HELPER, "any declared surface accepted", r"ACQUISITION_SURFACE, url\)", '"data", url)'),
    (
        HELPER,
        "an undeclared host admitted under a strict profile",
        r"    pb\._record_refusal\(ACQUISITION_SURFACE, refusal\)\n    raise refusal\n",
        "    return effective, None\n",
    ),
    (
        HELPER,
        "a broken boundary treated as none",
        r"boundary = None\n        security_profile = None",
        "boundary = None",
    ),
    (
        HELPER,
        "a declared read through the resolver's own transport (P4c-C before F1)",
        r"(?s)        try:\n            answer = pb\.guarded_fetch_in_boundary\("
        r".*?return cast\(R, answer\)",
        "        return fetch(url, pb.endpoint_connection_policy(endpoint), **kwargs)",
    ),
    (
        HELPER,
        "an explicit caller policy ignored for a declared endpoint",
        r"if explicit_policy is None",
        "if True",
    ),
    (
        HELPER,
        "an explicit policy's shape left to the boundary, unrecorded",
        r"if endpoint is not None and _shape_admitted\(url, explicit_policy\):",
        "if endpoint is not None:",
    ),
    (
        HELPER,
        "a tcp declaration admitted as a read",
        r"except pb\.InvalidBoundaryRequestError:\n                pass",
        "except pb.InvalidBoundaryRequestError:\n                return effective, None",
    ),
    (
        SNAPSHOT,
        "the commit-tree resolver drops the caller's explicit policy",
        r"(?s)(def fetch_commit_tree_sha\(.*?GitHubDestinationRefusedError, )policy\)",
        r"\1None)",
    ),
    (
        SNAPSHOT,
        "the tree-listing resolver drops the caller's explicit policy",
        r"(?s)(def list_tree_recursive\(.*?GitHubDestinationRefusedError, )policy\)",
        r"\1None)",
    ),
    (
        SNAPSHOT,
        "capture hands its defaulted public policy down as explicit",
        r"ref=ref,\n        base_url=base_url,\n        policy=policy,",
        "ref=ref,\n        base_url=base_url,\n        policy=active_policy,",
    ),
    (
        BOUNDARY,
        "the boundary's declared-network containment dropped",
        r"        if address not in endpoint\.network:\n",
        "        if False:\n",
    ),
    (
        HELPER,
        "the refusal not recorded",
        r"    pb\._record_refusal\(ACQUISITION_SURFACE, refusal\)\n",
        "",
    ),
    (
        TOKEN,
        "repository access validation unchecked",
        WRAP.format("GitHubDestinationRefusedError"),
        "pass",
    ),
    (
        TOKEN,
        "the GitHub refusal leaks the message slot",
        r"super\(\).__init__\(ACQUISITION_REFUSAL_MESSAGE\)",
        'super().__init__("refused: api.github.com")',
    ),
    (LISTING, "repository listing unchecked", WRAP.format("GitHubDestinationRefusedError"), "pass"),
    (BRANCHES, "branch listing unchecked", WRAP.format("GitHubDestinationRefusedError"), "pass"),
    (
        BRANCHES,
        "ref resolution unchecked (second)",
        r"(?s)("
        + WRAP.format("GitHubDestinationRefusedError")
        + r".*?)"
        + WRAP.format("GitHubDestinationRefusedError"),
        r"\1pass",
    ),
    (SNAPSHOT, "commit tree unchecked", WRAP.format("GitHubDestinationRefusedError"), "pass"),
    (
        SNAPSHOT,
        "capture drops the profile for its sub-calls",
        r"(?s)(def capture_github_source_snapshot.*?)security_profile=security_profile,",
        r"\1security_profile=None,",
    ),
    (
        HF,
        "Hugging Face snapshot unchecked",
        WRAP.format("HuggingFaceDestinationRefusedError"),
        "pass",
    ),
    (
        HF,
        "the artifact entry drops the profile",
        r"(?s)(def resolve_and_verify_huggingface_artifact.*?)security_profile=security_profile,",
        r"\1security_profile=\"standard\",",
    ),
    (
        DIGEST,
        "the digest resolver drops the profile",
        r"security_profile=inputs\.security_profile,",
        'security_profile="standard",',
    ),
    (LISTING_CRUD, "the listing CRUD passes no profile", r"security_profile=security_profile,", ""),
    (
        BRANCH_ROUTES,
        "the branch route maps the refusal as an outage",
        r"status_code=403, detail=exc\.code",
        "status_code=502, detail=str(exc)",
    ),
]


def run_faults() -> None:
    originals = {path: path.read_text(encoding="utf-8") for path, *_ in FAULTS}
    try:
        for path, description, pattern, replacement in FAULTS:
            mutated, count = re.subn(pattern, replacement, originals[path], count=1)
            check("FTF-H027-P4C-C-FAULT", f"fault pattern matches once: {description}", count == 1)
            if count != 1:
                continue
            path.write_text(mutated, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve())],
                    env={**os.environ, "FTFH027P4CC_SUITE_FAULT": "1"},
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            finally:
                path.write_text(originals[path], encoding="utf-8")
            check(
                "FTF-H027-P4C-C-FAULT",
                f"fault turns the suite RED: {description}",
                proc.returncode != 0,
            )
            print(f"  fault -> {'RED' if proc.returncode else 'GREEN (!)'}: {description}")
    finally:
        for path, text in originals.items():
            path.write_text(text, encoding="utf-8")
    for path, text in originals.items():
        check(
            "FTF-H027-P4C-C-FAULT",
            f"restored byte-identical: {path.name}",
            path.read_text(encoding="utf-8") == text,
        )


def main() -> int:
    os.environ.pop(pb.BOUNDARY_ENV_VAR, None)
    pb._RUNTIME.clear()
    socket.setdefaulttimeout(30)
    test_resolvers()
    test_helper()
    test_declared_containment()
    test_wiring()
    test_hugging_face_contracts()
    test_github_contracts()
    test_crud_contracts()
    if (
        os.environ.get("FTFH027P4CC_SUITE_FAULT") != "1"
        and not FAILURES
        and not UNDER_MUTATION_GATE
    ):
        run_faults()
    if FAILURES:
        print("\n".join(FAILURES))
        print(f"FTF-H027-P4c-C: {len(FAILURES)} failure(s)")
        return 1
    print("FTF-H027-P4c-C: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
