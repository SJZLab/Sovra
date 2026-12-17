#!/usr/bin/env python3
"""FTF-04A31-P1 -- the private-repository qualification harness, proven offline.

The live proof (tests/integration/test_ftf_04a31_private_github.py) runs only with the owner's
GitHub App credentials. This proof shows, without them and without a network:

  BLOCKED   without its four GitHub inputs the live proof exits 2 and prints BLOCKED_EXTERNAL,
            naming what is missing (never a pass, never a skip); with some missing, the same
  HOST      only https://api.github.com, spelled exactly, is accepted (`github_host_refused`)
  READONLY  the token's grant from GitHub is accepted only when it is non-empty and every
            permission is `read` (`write_scoped_token_refused`); the mint request asks for exactly
            contents:read and metadata:read, for the one repository
  PRIVATE   the listing entry is accepted only when `private` is exactly true
            (`public_repository_refused`)
  JWT       the App's JWT is RS256, signed by the App's key, issued by the App id, valid at most ten
            minutes; a key that is not an RSA private key is refused
  WIRING    the live proof checks the host and the repository before any call, checks GitHub's
            grant, checks `private` on the listing's own entry, and builds every router with its
            production defaults (no GitHub base-URL or policy override)

Criterion ids FTF-04A31-P1-BLOCKED, -HOST, -READONLY, -PRIVATE, -JWT, -WIRING. Every fault
(in-memory) must turn it RED. Run: uv run python3 tests/tasks/test_ftf_04a31.py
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


def blocked_problems(script: Path = LIVE) -> list[str]:
    found: list[str] = []
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_04A31_")}
    for label, extra in (
        ("no inputs", {}),
        ("three of four", {n: "x" for n in live.GITHUB_INPUTS[:3]}),
        ("an empty value", {**{n: "x" for n in live.GITHUB_INPUTS[:3]}, live.GITHUB_INPUTS[3]: ""}),
    ):
        run = subprocess.run(
            [sys.executable, str(script)],
            env={**base_env, **extra},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        missing = [n for n in live.GITHUB_INPUTS if not extra.get(n)]
        if run.returncode != 2 or "BLOCKED_EXTERNAL" not in run.stdout:
            found.append(f"{label}: exit {run.returncode}, {run.stdout.strip()[-120:]}")
        elif not all(n in run.stdout for n in missing):
            found.append(f"{label}: the missing inputs are not named")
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
    first_call = min(
        (run_body.find(n) for n in ("mint_installation_token(", "_github(", "_store_inputs(")),
        default=-1,
    )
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
    if 'if status != 201 or not isinstance(answer, dict) or not answer.get("token"):' not in text:
        found.append("a failed mint is not BLOCKED")
    return found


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

_ORIG_HOST, _ORIG_READ, _ORIG_PRIVATE = live.check_host, live.check_read_only, live.check_private

FAULTS: list[tuple[str, Callable[[], list[str]]]] = [
    ("BLOCKED exits 0", lambda: _blocked_with("sys.exit(2)", "sys.exit(0)")),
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
            lambda e: None
            if isinstance(e, dict) and e.get("private") is not False
            else _ORIG_PRIVATE(e),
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
                "build_github_repository_listing_router(session_factory, **auth)",
                "build_github_repository_listing_router(session_factory,"
                " github_api_base_url_factory=lambda: 'https://x', **auth)",
            )
        ),
    ),
    (
        "the listing entry not checked",
        lambda: wiring_problems(
            TEXT.replace("check_private(entry)", "check_private({'private': True})")
        ),
    ),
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
        ("FTF-04A31-P1-HOST", host_problems),
        ("FTF-04A31-P1-READONLY", lambda: readonly_problems() + mint_problems()),
        ("FTF-04A31-P1-PRIVATE", private_problems),
        ("FTF-04A31-P1-JWT", jwt_problems),
        ("FTF-04A31-P1-WIRING", lambda: wiring_problems(TEXT)),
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
