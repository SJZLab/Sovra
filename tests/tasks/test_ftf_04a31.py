#!/usr/bin/env python3
"""FTF-04A31-P1 -- the private-repository qualification harness, proven offline.

The live proof (tests/integration/test_ftf_04a31_private_github.py) runs only with the owner's
GitHub App credentials. This proof shows, without them and without a network:

  BLOCKED   with none of its four GitHub inputs the live proof exits 2, prints BLOCKED_EXTERNAL
            naming them and writes BLOCKED_EXTERNAL to the CI job summary (never a pass, never a
            skip); with some but not all set it exits 1 MISCONFIGURED naming exactly the missing
            ones (FTF-04A31-F2)
  CIGATE    (FTF-04A31-F2) the CI job's first step, run as GitHub runs it: none set -> exit 0
            and BLOCKED_EXTERNAL in the job summary; some set -> the job fails; all four -> on;
            under both `bash -e` and `bash -eo pipefail`; the step has only name/id/run (no gate,
            env, shell or soft failure); the job env maps each input to its own secret; every
            working step needs all four
  HOST      only https://api.github.com, spelled exactly, is accepted (`github_host_refused`)
  READONLY  the token's grant from GitHub is accepted only when it is exactly the requested
            contents:read and metadata:read (`write_scoped_token_refused`); a refused mint is a
            typed failure, not BLOCKED; the mint request asks for exactly
            contents:read and metadata:read, for the one repository
  PRIVATE   the listing entry is accepted only when `private` is exactly true
            (`public_repository_refused`)
  JWT       the App's JWT is RS256, signed by the App's key, issued by the App id, valid at most ten
            minutes; a key that is not an RSA private key is refused
  WALK      the live proof's own `_walk`, driven against scripted Factory and GitHub answers (the
            create answer runs the real route's payload validation), passes on correct answers
            and flags each of 22 wrong ones; a copy with any check weakened fails this
  WIRING    the live proof checks the host and the repository before any call, checks GitHub's
            grant, checks `private` on the listing's own entry, and builds every router with its
            production defaults (no GitHub base-URL or policy override)

Criterion ids FTF-04A31-F2-CIGATE, FTF-04A31-P1-BLOCKED, -HOST, -READONLY, -PRIVATE, -JWT, -WALK,
-WIRING. Every fault (in-memory) must turn it RED. Run: uv run python3 tests/tasks/test_ftf_04a31.py
"""

from __future__ import annotations

import base64
import contextlib
import functools
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest.mock
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
LIVE = ROOT / "tests" / "integration" / "test_ftf_04a31_private_github.py"
_spec = importlib.util.spec_from_file_location("ftf_04a31_live", LIVE)
assert _spec and _spec.loader
live = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(live)

FAILURES: list[str] = []


def check(cid: str, description: str, condition: bool) -> None:
    if condition:
        print(f"ok   [{cid}] {description}")
    else:
        FAILURES.append(f"[{cid}] {description}")
        print(f"FAIL [{cid}] {description}")


def _refused(fn: Callable[[], object]) -> str | None:
    try:
        fn()
    except live.Refused as exc:
        return str(exc.code)
    return None


def _partial_subsets() -> list[tuple[str, dict[str, str]]]:
    """All 14 non-empty proper subsets of the four inputs, each set to a value."""
    import itertools

    names = live.GITHUB_INPUTS
    return [
        (
            f"only {'+'.join(n.removeprefix('SOVRA_04A31_GITHUB_') for n in chosen)}",
            dict.fromkeys(chosen, "x"),
        )
        for size in range(1, len(names))
        for chosen in itertools.combinations(names, size)
    ]


def _run_live(script: Path, extra: dict[str, str]) -> tuple[int, str, str]:
    import tempfile

    base_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("SOVRA_04A31_") and k != "GITHUB_STEP_SUMMARY"
    }
    with tempfile.TemporaryDirectory() as d:
        summary = Path(d) / "summary.md"
        run = subprocess.run(
            [sys.executable, str(script)],
            env={**base_env, "GITHUB_STEP_SUMMARY": str(summary), **extra},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        written = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return run.returncode, run.stdout, written


def blocked_problems(script: Path = LIVE) -> list[str]:
    found: list[str] = []
    # none set: BLOCKED_EXTERNAL, exit 2, all four named, and the job summary says it did not run
    code, out, summary = _run_live(script, {})
    if code != 2 or "BLOCKED_EXTERNAL" not in out:
        found.append(f"no inputs: exit {code}, {out.strip()[-120:]}")
    elif not all(n in out for n in live.GITHUB_INPUTS):
        found.append("no inputs: the missing inputs are not named")
    if "BLOCKED_EXTERNAL" not in summary or "did not run" not in summary:
        found.append(f"no inputs: the job summary does not say BLOCKED_EXTERNAL ({summary!r})")
    # some set (FTF-04A31-F2): a failure, exit 1, naming exactly what is missing, never BLOCKED
    partial = [
        ("an empty value", {**{n: "x" for n in live.GITHUB_INPUTS[:3]}, live.GITHUB_INPUTS[3]: ""}),
        *_partial_subsets(),
    ]
    for label, extra in partial:
        code, out, summary = _run_live(script, extra)
        missing = [n for n in live.GITHUB_INPUTS if not extra.get(n)]
        if code != 1 or "MISCONFIGURED" not in out or "BLOCKED_EXTERNAL" in out + summary:
            found.append(f"{label}: exit {code}, {out.strip()[-120:]}")
        elif not all(n in out for n in missing) or any(
            n in out.split("missing:")[-1] for n in live.GITHUB_INPUTS if n not in missing
        ):
            found.append(f"{label}: the missing inputs are not named exactly")
    return found


_NOTICE = "Without the owner's GitHub App secrets the real run is BLOCKED_EXTERNAL"
_ALL_SET = " && ".join(f"env.{n} != ''" for n in live.GITHUB_INPUTS)


def _workflow_defaults(ci: str) -> dict[str, Any]:
    import yaml

    workflow = yaml.safe_load(ci)
    return {"defaults": workflow["defaults"]} if "defaults" in workflow else {}


def _job(ci: str) -> dict[str, Any]:
    import yaml

    return dict(yaml.safe_load(ci)["jobs"]["private-github-integration"])


def _run_check_step(script: str, extra: dict[str, str], flags: str) -> tuple[int, str]:
    """Run the check step's own `run:` script the way GitHub runs it: a step with no `shell:`
    runs as `bash -e {0}`; `shell: bash` adds `-o pipefail`. The proof runs both."""
    import tempfile

    env = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_04A31_")}
    with tempfile.TemporaryDirectory() as d:
        summary = Path(d) / "summary.md"
        summary.touch()
        run = subprocess.run(
            ["bash", "--noprofile", "--norc", *flags.split(), "-c", script],
            env={**env, "GITHUB_STEP_SUMMARY": str(summary), **extra},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return run.returncode, summary.read_text(encoding="utf-8")


def ci_gate_problems(ci: str) -> list[str]:
    """FTF-04A31-F2 in the CI job itself: the first step checks the four secrets with no gate of
    its own; with none it exits 0 and writes BLOCKED_EXTERNAL to the job summary, with some but
    not all it fails, with all four it passes; every step that does work is gated on all four
    secrets being set (so with none nothing runs, and after a failed check nothing runs)."""
    found: list[str] = []
    try:
        job = _job(ci)
    except Exception as exc:  # a malformed job is a finding, not a crash
        return [f"the job does not parse: {type(exc).__name__}"]
    steps = list(job.get("steps") or [])
    if not steps or steps[0].get("id") != "github-app-secrets":
        return ["the secrets check is not the job's first step"]
    check = steps[0]
    if "defaults" in job or "defaults" in _workflow_defaults(ci):
        found.append("a defaults block can change how the check step runs")
    if not set(check) <= {"name", "id", "run"} or "continue-on-error" in job:
        # no gate, env override, shell override or soft failure on the check
        found.append(f"the secrets check carries keys beyond name/id/run: {sorted(check)}")
    env = dict(job.get("env") or {})
    for name in live.GITHUB_INPUTS:
        if str(env.get(name, "")).replace(" ", "") != "${{secrets." + name + "}}":
            found.append(f"the job env does not map {name} to its own secret")
    script = str(check.get("run") or "")
    names = live.GITHUB_INPUTS
    for label, extra, want_ok, want_blocked in (
        ("none set", {}, True, True),
        ("none set (empty values)", {n: "" for n in names}, True, True),
        ("three and one empty", {**{n: "x" for n in names[:3]}, names[3]: ""}, False, False),
        *((label, extra, False, False) for label, extra in _partial_subsets()),
        ("all four", {n: "x" for n in names}, True, False),
    ):
        for flags in ("-e", "-eo pipefail"):
            code, summary = _run_check_step(script, extra, flags)
            blocked = "BLOCKED_EXTERNAL" in summary and "did not run" in summary
            if (code == 0) != want_ok or blocked != want_blocked:
                found.append(f"{label} (bash {flags}): exits {code}, summary BLOCKED={blocked}")
    for step in steps[1:]:
        if step.get("name") == _NOTICE and str(step.get("run", "")).startswith("echo "):
            continue  # the notice step only echoes; it does no work
        if str(step.get("if", "")).strip() != _ALL_SET:
            found.append(
                f"the step {step.get('name') or step.get('uses')!r} is not gated on all four"
            )
    return found


def host_problems() -> list[str]:
    found: list[str] = []
    if _refused(lambda: live.check_host("https://api.github.com")) is not None:
        found.append("the real GitHub API is refused")
    for base in (
        "https://api.github.com/",
        "http://api.github.com",
        "https://api.github.com.evil.example",
        "https://ghe.example.com/api/v3",
        "https://API.GITHUB.COM",
        "https://api.github.com:443",
        "",
        None,
    ):
        if _refused(functools.partial(live.check_host, base)) != "github_host_refused":
            found.append(f"{base!r} is accepted")
    return found


def readonly_problems() -> list[str]:
    found: list[str] = []
    if _refused(lambda: live.check_read_only({"contents": "read", "metadata": "read"})):
        found.append("a read-only grant is refused")
    for grant in (
        {"contents": "write", "metadata": "read"},
        {"contents": "read", "metadata": "read", "administration": "write"},
        {"contents": "admin"},
        {"contents": "READ"},
        {"contents": True},
        {"contents": "read", "metadata": "read", "issues": "read"},
        {"contents": "read"},
        {},
        None,
        ["read"],
    ):
        if _refused(functools.partial(live.check_read_only, grant)) != "write_scoped_token_refused":
            found.append(f"{grant!r} is accepted")
    body = live.token_request_body("acme/private-agent")
    if body != {
        "repositories": ["private-agent"],
        "permissions": {"contents": "read", "metadata": "read"},
    }:
        found.append(f"the mint request asks for more than read-only on one repository ({body})")
    if live.READ_ONLY_PERMISSIONS != {"contents": "read", "metadata": "read"}:
        found.append("the requested permissions are not exactly contents:read and metadata:read")
    return found


def private_problems() -> list[str]:
    found: list[str] = []
    if _refused(lambda: live.check_private({"repository_identity": "a/b", "private": True})):
        found.append("a private entry is refused")
    entries: tuple[object, ...] = (
        {"private": False},
        {"repository_identity": "a/b"},
        {"private": "true"},
        {"private": 1},
        None,
        [],
    )
    for entry in entries:
        if _refused(functools.partial(live.check_private, entry)) != "public_repository_refused":
            found.append(f"{entry!r} is accepted")
    return found


def _key() -> tuple[str, Any]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


def _unb64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def jwt_problems() -> list[str]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding

    found: list[str] = []
    pem, public = _key()
    token = live.app_jwt("123456", pem, 1_800_000_000)
    header_b64, claims_b64, sig_b64 = token.split(".")
    header, claims = json.loads(_unb64(header_b64)), json.loads(_unb64(claims_b64))
    if header != {"alg": "RS256", "typ": "JWT"}:
        found.append(f"the header is {header}")
    if claims.get("iss") != "123456" or not 0 < claims["exp"] - claims["iat"] <= 600:
        found.append(f"the claims are {claims}")
    if not claims["iat"] <= 1_800_000_000 < claims["exp"]:
        found.append("the token is not valid at the time it is made")
    try:
        public.verify(
            _unb64(sig_b64),
            f"{header_b64}.{claims_b64}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature:
        found.append("the signature is not the App key's RS256 signature")
    other_pem, _ = _key()
    if live.app_jwt("123456", other_pem, 1_800_000_000).split(".")[2] == sig_b64:
        found.append("another key gives the same signature")
    ec_pem = (
        ec.generate_private_key(ec.SECP256R1())
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    for label, bad in (("an EC key", ec_pem), ("not a key", "-----BEGIN NOTHING-----")):
        if _refused(functools.partial(live.app_jwt, "1", bad, 1)) != "github_app_key_invalid":
            found.append(f"{label} is accepted")
    return found


def mint_problems() -> list[str]:
    """The mint path refuses GitHub's answer when it grants more than read, before any route."""
    found: list[str] = []
    pem, _ = _key()
    answers = [
        (201, {"token": "ghs_x", "permissions": {"contents": "read", "metadata": "read"}}),
        (201, {"token": "ghs_x", "permissions": {"contents": "write", "metadata": "read"}}),
    ]
    sent: list[Any] = []

    def fake_github(method: str, path: str, **kwargs: Any) -> Any:
        sent.append((method, path, kwargs.get("body")))
        return answers.pop(0)

    with unittest.mock.patch.object(live, "_github", fake_github):
        token, granted = live.mint_installation_token("1", "42", pem, "acme/private-agent")
        if (token, granted) != ("ghs_x", {"contents": "read", "metadata": "read"}):
            found.append("a read-only grant is not returned")
        if sent[0][:2] != ("POST", "/app/installations/42/access_tokens") or sent[0][2] != (
            live.token_request_body("acme/private-agent")
        ):
            found.append(f"the mint request is not the scoped read-only one ({sent[0]})")
        if _refused(lambda: live.mint_installation_token("1", "42", pem, "acme/private-agent")) != (
            "write_scoped_token_refused"
        ):
            found.append("a write grant from GitHub is accepted")
    return found


def wiring_problems(text: str) -> list[str]:
    found: list[str] = []
    run_body = text[text.index("def run(") : text.index("def _walk(")]
    calls = [run_body.find(n) for n in ("mint_installation_token(", "_github(", "_walk(")]
    first_call = min((at for at in calls if at >= 0), default=-1)
    for needle, what in (
        ("check_host(", "the host is checked"),
        ("check_repository(", "the repository is checked"),
    ):
        at = run_body.find(needle)
        if at < 0 or at > first_call:
            found.append(f"{what} before any call")
    if 'check_read_only(answer.get("permissions"))' not in text:
        found.append("GitHub's grant is not checked")
    if "check_private(entry)" not in text:
        found.append("the listing's own entry is not checked for private")
    build = text[text.index("def _build_app(") : text.index("def _find_in_listing(")]
    if "github_api_base_url_factory" in build or "github_connection_policy_factory" in build:
        found.append("a router is built with a GitHub base-URL or policy override")
    for builder in (
        "build_target_application_connection_router(",
        "build_github_repository_listing_router(",
        "build_github_branch_ref_router(",
        "build_github_source_snapshot_router(",
        "build_discovered_agent_candidate_router(",
        "build_discovered_agent_candidate_selection_router(",
    ):
        if f"app.include_router({builder}" not in build.replace("\n", "").replace("    ", ""):
            found.append(f"{builder} is not mounted")
    if 'raise Refused("github_app_mint_failed")' not in text:
        found.append("a failed mint is not a typed failure")
    return found


# -- the walk, driven offline ---------------------------------------------------------------------

_TOKEN = "ghs_" + "t" * 36
_REPO = "sjz-example/private-agent"
_REF = "main"
_SHA_S = "a" * 40
_TREE_T = "b" * 40
_CONN = "11111111-1111-4111-8111-111111111111"
_SNAP = "22222222-2222-4222-8222-222222222222"
_BAO_REF = "openbao://secret/data/sovra/target-connections/conn-04a31"


def _scene(**over: Any) -> dict[str, Any]:
    scene: dict[str, Any] = {
        "unauthenticated": 404,
        "private": True,
        "resolved": _SHA_S,
        "github_commit": _SHA_S,
        "snapshot_commit": _SHA_S,
        "snapshot_tree": _TREE_T,
        "github_tree": _TREE_T,
        "secret": _TOKEN,
        "selected_branch": _REF,
        "row": (_SHA_S, _TREE_T, _CONN),
        "selections": 0,
        "captured": 1,
        "candidates": {"total": 0, "items": []},
        "foreign": 401,
        "access_mode": None,
        "has_credential": True,
        "echo_token": False,
        "bao_ref": _BAO_REF,
        "resolve_status": 200,
        "snapshot_status": 201,
        "candidates_status": 200,
        "capture_method": "github_resolved_commit",
    }
    scene.update(over)
    return scene


class _Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar_one(self) -> Any:
        return self.value

    def one(self) -> Any:
        return self.value


class _Conn:
    def __init__(self, scene: dict[str, Any]) -> None:
        self.scene = scene

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> _Result:
        if "credential_secret_ref" in sql:
            return _Result(self.scene["bao_ref"] if params["i"] == _CONN else None)
        if "selected_branch" in sql:
            return _Result(self.scene["selected_branch"] if params["i"] == _CONN else None)
        if "from target_source_snapshots" in sql:
            return _Result(self.scene["row"] if params["i"] == _SNAP else None)
        if "discovered_agent_candidate.selected" in sql:
            return _Result(self.scene["selections"] if params["s"] == _SNAP else -1)
        if "target_source_snapshot.github_captured" in sql:
            return _Result(self.scene["captured"] if params["s"] == _SNAP else -1)
        raise AssertionError(f"unexpected SQL: {sql}")


class _Engine:
    def __init__(self, scene: dict[str, Any]) -> None:
        self.scene = scene

    def connect(self) -> _Conn:
        return _Conn(self.scene)


def _factory_call(scene: dict[str, Any]) -> Callable[..., tuple[int, Any]]:
    """The Factory's routes as scripted answers; the create answer runs the route's own real
    payload validation, so a payload the real route refuses is refused here too."""
    from app.target_connectors.target_application_connection_crud import (
        _validate_connector_shape,
    )
    from app.target_connectors.target_application_connection_schema import (
        TargetApplicationConnectionValidationError,
        validate_repository_url_or_none,
    )

    def call(base: str, method: str, path: str, principal: str, payload: Any = None) -> Any:
        body = payload or {}
        if principal != "admin":
            return 401, {}
        if method == "POST" and path == "/p":
            try:
                _validate_connector_shape(
                    connector_type=str(body.get("connector_type")),
                    repository_url_redacted=validate_repository_url_or_none(
                        body.get("repository_url_redacted")
                    ),
                    credential=body.get("credential"),
                )
            except TargetApplicationConnectionValidationError as exc:
                return 400, {"detail": str(exc)}
            created = {
                "id": _CONN,
                "access_mode": scene["access_mode"] or body.get("access_mode"),
                "has_credential": scene["has_credential"],
            }
            if scene["echo_token"]:
                created["credential"] = body.get("credential")
            return 201, created
        if path == "/p/github-repositories":
            if body.get("credential") != _TOKEN:
                return scene["foreign"], {}
            entry = {"repository_identity": _REPO, "private": scene["private"]}
            return 200, {
                "repositories": [{**entry, "default_branch": _REF}],
                "has_next_page": False,
            }
        if path == "/p/github-resolve-ref" and body.get("ref") == _REF:
            return scene["resolve_status"], {"resolved_commit_sha": scene["resolved"]}
        if path == f"/p/{_CONN}/github-source-snapshot" and body.get("ref") == scene["resolved"]:
            return scene["snapshot_status"], {
                "id": _SNAP,
                "commit_sha": scene["snapshot_commit"],
                "tree_hash": scene["snapshot_tree"],
                "capture_method": scene["capture_method"],
            }
        if path == f"/p/{_CONN}/snapshots/{_SNAP}/candidates":
            return scene["candidates_status"], scene["candidates"]
        return 404, {}

    return call


def _github_stub(scene: dict[str, Any]) -> Callable[..., tuple[int, Any]]:
    def github(method: str, path: str, *, token: str | None = None, body: Any = None) -> Any:
        if token is None:
            return scene["unauthenticated"], {}
        if token != _TOKEN:
            return 401, {}
        if path == f"/repos/{_REPO}/commits/{_REF}":
            return 200, {"sha": scene["github_commit"]}
        if path == f"/repos/{_REPO}/git/commits/{scene['resolved']}":
            return 200, {"tree": {"sha": scene["github_tree"]}}
        return 404, {}

    return github


class _Smi:
    def __init__(self, scene: dict[str, Any]) -> None:
        self.scene = scene

    def resolve_secret_ref(self, ref: str, *, config: Any) -> str | None:
        return self.scene["secret"] if ref == self.scene["bao_ref"] else None


def walk_problems(module: Any = None, **over: Any) -> list[str]:
    """Drive the live proof's own `_walk` against scripted answers; return what it flagged."""
    module = module or live
    scene = _scene(**over)
    module.FAILURES.clear()
    with (
        unittest.mock.patch.object(module, "_call", _factory_call(scene)),
        unittest.mock.patch.object(module, "_github", _github_stub(scene)),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        module._walk(
            "http://x", "/p", _TOKEN, _REPO, {}, _Smi(scene), object(), _Engine(scene), str
        )
    found = list(module.FAILURES)
    module.FAILURES.clear()
    return found


def _walk_with(old: str, new: str) -> Any:
    """A code fault: drive `_walk` from a copy of the live file with one check weakened, in a
    scenario where that check is the only thing that can notice."""
    import tempfile

    source = LIVE.read_text(encoding="utf-8")
    if source.count(old) != 1:
        return None  # the fault no longer applies: not RED, so the row fails loudly
    with tempfile.TemporaryDirectory() as d:
        copy = Path(d) / "live_fault.py"
        copy.write_text(source.replace(old, new), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("ftf_04a31_fault", copy)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


# each wrong answer the walk exists to catch
WRONG_ANSWERS: list[tuple[str, dict[str, Any]]] = [
    ("the repository visible without a token", {"unauthenticated": 200}),
    ("the stored ref resolves to another token", {"secret": "ghs_other"}),
    ("the listing reports private: false", {"private": False}),
    ("the resolved sha is not GitHub's commit", {"github_commit": "d" * 40}),
    ("the recorded ref differs", {"selected_branch": "develop"}),
    ("the snapshot commit differs", {"snapshot_commit": "e" * 40}),
    ("the snapshot tree is not GitHub's tree", {"snapshot_tree": "c" * 40}),
    ("the stored row differs", {"row": (_SHA_S, "c" * 40, _CONN)}),
    ("a candidate is listed", {"candidates": {"total": 1, "items": [{}]}}),
    ("a selection is recorded", {"selections": 1}),
    ("the capture record is not seen", {"captured": 0}),
    ("a foreign credential is accepted", {"foreign": 200}),
    ("the create answer echoes the token", {"echo_token": True}),
    ("the connection is not read-only", {"access_mode": "read_write"}),
    ("the connection has no credential", {"has_credential": False}),
    ("the stored ref is not an OpenBao ref", {"bao_ref": "vault://secret/conn-04a31"}),
    ("the stored ref holds the token", {"bao_ref": f"openbao://secret/{_TOKEN}"}),
    ("the resolved sha is not 40 hex", {"resolved": "A" * 40, "github_commit": "A" * 40}),
    ("resolve-ref answers 201, not 200", {"resolve_status": 201}),
    ("the snapshot answers 200, not 201", {"snapshot_status": 200}),
    ("the snapshot capture method differs", {"capture_method": "local_copy"}),
    ("the candidates listing answers 201, not 200", {"candidates_status": 201}),
]


def walk_suite_problems(module: Any = None) -> list[str]:
    """The correct answers pass the walk; every wrong answer turns it RED."""
    found: list[str] = []
    clean = walk_problems(module)
    if clean:
        found.append(f"the correct answers are flagged: {clean[:2]}")
    for label, over in WRONG_ANSWERS:
        if not walk_problems(module, **over):
            found.append(f"not caught: {label}")
    return found


def _code_fault(old: str, new: str) -> list[str]:
    module = _walk_with(old, new)
    if module is None:
        return []
    return walk_suite_problems(module)


# -- faults (in memory) --------------------------------------------------------------------------


def _with(name: str, replacement: Any, run: Callable[[], list[str]]) -> list[str]:
    with unittest.mock.patch.object(live, name, replacement):
        return run()


def _blocked_with(old: str, new: str) -> list[str]:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        copy = Path(d) / "live.py"
        copy.write_text(LIVE.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
        return blocked_problems(copy)


TEXT = LIVE.read_text(encoding="utf-8")
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def _in_job(old: str, new: str) -> str:
    """The CI text with one change made inside the private-github-integration job only."""
    start = CI.index("\n  private-github-integration:")
    end = CI.index("\n  argilla-identity-scope-integration:")
    job = CI[start:end]
    if job.count(old) != 1:
        return CI  # the fault no longer applies: not RED, so the row fails loudly
    return CI[:start] + job.replace(old, new) + CI[end:]


_ORIG_HOST, _ORIG_READ, _ORIG_PRIVATE = live.check_host, live.check_read_only, live.check_private

FAULTS: list[tuple[str, Callable[[], list[str]]]] = [
    ("BLOCKED exits 0", lambda: _blocked_with("sys.exit(2)", "sys.exit(0)")),
    (
        "a partial configuration is BLOCKED (F2)",
        lambda: _blocked_with("if len(missing) == len(GITHUB_INPUTS):", "if missing:"),
    ),
    (
        "a partial configuration passes (F2)",
        lambda: _blocked_with(
            "        return 1\n    code = run(env)", "        return 0\n    code = run(env)"
        ),
    ),
    (
        "two missing read as BLOCKED (F2)",
        lambda: _blocked_with(
            "if len(missing) == len(GITHUB_INPUTS):", "if len(missing) in (2, len(GITHUB_INPUTS)):"
        ),
    ),
    (
        "the job summary is not written (F2)",
        lambda: _blocked_with('summary = os.environ.get("GITHUB_STEP_SUMMARY")', "summary = None"),
    ),
    (
        "the CI check lets a partial configuration pass (F2)",
        lambda: ci_gate_problems(_in_job("            exit 1\n", "            exit 0\n")),
    ),
    (
        "the CI check counts only three secrets (F2)",
        lambda: ci_gate_problems(_in_job(' "$SOVRA_04A31_GITHUB_REPOSITORY"; do', "; do")),
    ),
    (
        "the CI check does not write the summary (F2)",
        lambda: ci_gate_problems(_in_job('>> "$GITHUB_STEP_SUMMARY"', "")),
    ),
    (
        "the CI check fails when none are set (F2)",
        lambda: ci_gate_problems(_in_job("-eq 0 ]; then", "-eq 0 ]; then\n            exit 1")),
    ),
    (
        "the CI check fails when all four are set (F2)",
        lambda: ci_gate_problems(_in_job('"$set" -ne 4 ]', '"$set" -ne 99 ]')),
    ),
    (
        "the CI check is gated on the secrets (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "        id: github-app-secrets\n",
                "        id: github-app-secrets\n        if: env.SOVRA_04A31_GITHUB_APP_ID != ''\n",
            )
        ),
    ),
    (
        "the CI check may fail softly (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "        id: github-app-secrets\n",
                "        id: github-app-secrets\n        continue-on-error: true\n",
            )
        ),
    ),
    (
        "the CI check's env blanks the secrets (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "        id: github-app-secrets\n",
                "        id: github-app-secrets\n        env:\n"
                + "".join(f"          {n}: ''\n" for n in live.GITHUB_INPUTS),
            )
        ),
    ),
    (
        "the CI check's shell is overridden (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "        id: github-app-secrets\n",
                "        id: github-app-secrets\n        shell: bash -c true {0}\n",
            )
        ),
    ),
    (
        "the CI check's failure is piped away (F2, passes under bash -e)",
        lambda: ci_gate_problems(_in_job("            exit 1\n", "            exit 1 | cat\n")),
    ),
    (
        "an ungated working step hides behind a BLOCKED_EXTERNAL name (F2)",
        lambda: ci_gate_problems(
            _in_job(
                f"      - name: Install Python dependencies\n        if: {_ALL_SET}\n",
                "      - name: Install Python dependencies BLOCKED_EXTERNAL\n"
                "        if: always()\n",
            )
        ),
    ),
    (
        "the job env hardcodes one input (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "SOVRA_04A31_GITHUB_REPOSITORY: ${{ secrets.SOVRA_04A31_GITHUB_REPOSITORY }}",
                "SOVRA_04A31_GITHUB_REPOSITORY: ''",
            )
        ),
    ),
    (
        "the CI check lets exactly two pass (F2)",
        lambda: ci_gate_problems(
            _in_job('elif [ "$set" -ne 4 ]', 'elif [ "$set" -ne 4 ] && [ "$set" -ne 2 ]')
        ),
    ),
    (
        "the CI check lets only the second pass (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "          set=0\n",
                '          if [ -n "$SOVRA_04A31_GITHUB_INSTALLATION_ID" ] && '
                '[ -z "$SOVRA_04A31_GITHUB_APP_ID" ]; then exit 0; fi\n          set=0\n',
            )
        ),
    ),
    (
        "a job-level defaults shell (F2)",
        lambda: ci_gate_problems(
            _in_job(
                "    runs-on: ubuntu-24.04\n",
                "    runs-on: ubuntu-24.04\n    defaults:\n      run:\n"
                "        shell: bash -c true {0}\n",
            )
        ),
    ),
    (
        "a workflow-level defaults shell (F2)",
        lambda: ci_gate_problems(
            CI.replace("\njobs:\n", "\ndefaults:\n  run:\n    shell: bash -c true {0}\njobs:\n", 1)
        ),
    ),
    (
        "the CI check is not first (F2)",
        lambda: ci_gate_problems(_in_job("        id: github-app-secrets\n", "")),
    ),
    (
        "a working step runs with only one secret (F2)",
        lambda: ci_gate_problems(
            _in_job(
                f"        if: {_ALL_SET}\n        run: uv sync",
                "        if: env.SOVRA_04A31_GITHUB_APP_ID != ''\n        run: uv sync",
            )
        ),
    ),
    (
        "BLOCKED skips silently",
        lambda: _blocked_with('print(f"BLOCKED_EXTERNAL: {reason}")', "pass"),
    ),
    (
        "an empty input counted as present",
        lambda: _blocked_with("if not env.get(name)]", "if name not in env]"),
    ),
    (
        "the host checked by prefix",
        lambda: _with(
            "check_host",
            lambda b: None if str(b).startswith(live.GITHUB_API) else _ORIG_HOST(b),
            host_problems,
        ),
    ),
    (
        "the host check case-insensitive",
        lambda: _with(
            "check_host",
            lambda b: None if str(b).lower() == live.GITHUB_API else _ORIG_HOST(b),
            host_problems,
        ),
    ),
    ("a write grant accepted", lambda: _with("check_read_only", lambda g: g, readonly_problems)),
    (
        "an empty grant accepted",
        lambda: _with(
            "check_read_only", lambda g: g if g == {} else _ORIG_READ(g), readonly_problems
        ),
    ),
    (
        "the mint asks for write",
        lambda: _with(
            "READ_ONLY_PERMISSIONS", {"contents": "write", "metadata": "read"}, readonly_problems
        ),
    ),
    (
        "the mint not scoped to the repository",
        lambda: _with(
            "token_request_body",
            lambda r: {"permissions": dict(live.READ_ONLY_PERMISSIONS)},
            readonly_problems,
        ),
    ),
    (
        "a missing private flag accepted",
        lambda: _with(
            "check_private",
            lambda e: (
                None if isinstance(e, dict) and e.get("private") is not False else _ORIG_PRIVATE(e)
            ),
            private_problems,
        ),
    ),
    (
        "a truthy private flag accepted",
        lambda: _with(
            "check_private",
            lambda e: None if isinstance(e, dict) and e.get("private") else _ORIG_PRIVATE(e),
            private_problems,
        ),
    ),
    ("the mint grant not checked", lambda: _with("check_read_only", lambda g: g, mint_problems)),
    ("a ten-hour JWT", lambda: _with("app_jwt", _long_jwt, jwt_problems)),
    (
        "the host check after the first call",
        lambda: wiring_problems(
            TEXT.replace(
                "        check_host(env.get(",
                "        pass  # moved\n        check_host_later(env.get(",
                1,
            )
        ),
    ),
    (
        "a router with a base-URL override",
        lambda: wiring_problems(
            TEXT.replace(
                "build_github_repository_listing_router(\n",
                "build_github_repository_listing_router(\n"
                " github_api_base_url_factory=lambda: 'https://x',\n",
            )
        ),
    ),
    (
        "the listing entry not checked",
        lambda: wiring_problems(
            TEXT.replace("check_private(entry)", "check_private({'private': True})")
        ),
    ),
    # the walk: weakening any live check, or the create payload, turns the WALK suite RED
    (
        "create without repository_url_redacted (the real route answers 400)",
        lambda: _code_fault('"repository_url_redacted": f"https://github.com/{repository}",', ""),
    ),
    ("the 404-without-token check removed", lambda: _code_fault("status == 404)", "True)")),
    (
        "the OpenBao resolution check removed",
        lambda: _code_fault("and smi.resolve_secret_ref(ref, config=bao_config) == token,", ","),
    ),
    (
        "the commit cross-check removed",
        lambda: _code_fault('and commit.get("sha") == sha,', ","),
    ),
    (
        "the tree equality removed",
        lambda: _code_fault('and snapshot.get("tree_hash") == tree', "and True"),
    ),
    ("the selection count removed", lambda: _code_fault("and selections == 0", "and True")),
    ("the capture control removed", lambda: _code_fault("and captured == 1,", ",")),
    ("the private check skipped", lambda: _code_fault("check_private(entry)\n", "pass\n")),
]


def _long_jwt(app_id: str, pem: str, now: int) -> str:
    token = _ORIGINAL_JWT(app_id, pem, now)
    header, claims, sig = token.split(".")
    payload = json.loads(_unb64(claims))
    payload["exp"] = payload["iat"] + 36_000
    return ".".join([header, live._b64url(json.dumps(payload).encode()), sig])


_ORIGINAL_JWT = live.app_jwt


def main() -> int:
    for cid, fn in (
        ("FTF-04A31-P1-BLOCKED", blocked_problems),
        ("FTF-04A31-F2-CIGATE", lambda: ci_gate_problems(CI)),
        ("FTF-04A31-P1-HOST", host_problems),
        ("FTF-04A31-P1-READONLY", lambda: readonly_problems() + mint_problems()),
        ("FTF-04A31-P1-PRIVATE", private_problems),
        ("FTF-04A31-P1-JWT", jwt_problems),
        ("FTF-04A31-P1-WIRING", lambda: wiring_problems(TEXT)),
        ("FTF-04A31-P1-WALK", walk_suite_problems),
    ):
        found = fn()
        check(cid, f"holds ({found})", found == [])
    for label, run in FAULTS:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                found = run()
            except Exception as exc:
                found = [f"crashed: {type(exc).__name__}"]
        check(
            "FTF-04A31-P1-FAULT",
            f"fault -> RED: {label} ({found[:1]})",
            bool(found) and not found[0].startswith("crashed"),
        )
    if FAILURES:
        print(f"FTF-04A31-P1: {len(FAILURES)} failure(s)")
        return 1
    print(f"FTF-04A31-P1: all checks passed ({len(FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
