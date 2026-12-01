"""FTF-R004-P6 -- the inspect_ai ComponentVersionLock entry, checked at bridge run start.

Against the real installed `inspect-ai`, the repository `uv.lock` and the real FTF-04A26 isolated
tool-backend adapter (no mocks; a refusal case points the checker at a copied `uv.lock` or a
copied dist-info whose package files are symlinks to the real installed ones):

* the entry is valid against `$defs/componentVersionLock` of the frozen FTF-R001 schema (with
  the FTF-R001 validator) and a mutated entry is not -> test_entry_matches_the_frozen_schema
* every entry value equals what `uv.lock`, `importlib.metadata`, the installed RECORD and the
  run's own Inspect log say, recomputed here -> test_entry_values_are_independently_recomputed
* the bridge refuses at run start, before any adapter call, when the installed version, the
  locked hash, the uv.lock entry, the metadata or the installed files differ
  -> test_bridge_refuses_before_any_adapter_call
* a normal run carries the lock digest into the EvaluationRun compatibility tuple
  -> test_normal_run_records_the_lock_digest
* Control-plane P3 round-4 advisories: git's environment is read where the child inherits it
  (an `os.putenv` is seen) -> test_git_environment_is_what_the_child_inherits; concurrent
  guards save the caller's GIT_* on the first run in and restore it on the last run out
  -> test_concurrent_guards_share_one_pinned_git_environment (the planted-git-on-PATH case is
  in tests/tasks/test_ftf_r004_p3.py test_review2_process_allowlist_is_exact)

Run directly: python3 tests/tasks/test_ftf_r004_p6.py
"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.evaluation.adapters.inspect_adapter.component_lock as lock_mod  # noqa: E402
import workers.evaluation.adapters.inspect_adapter.runtime_bridge as bridge  # noqa: E402
from inspect_ai.log import read_eval_log  # noqa: E402
from scripts.architecture_lock import (  # noqa: E402
    COMPONENT_LOCK_SCHEMA_PATH,
    load_json,
    validate_instance,
)
from workers.evaluation.adapters.inspect_adapter.evaluation_run_recorder import (  # noqa: E402
    compatibility_tuple,
)
from workers.evaluation.adapters.inspect_adapter.runtime_bridge import BridgeError  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ftf_r004_p3_fixtures", ROOT / "tests" / "tasks" / "test_ftf_r004_p3.py"
)
assert _spec and _spec.loader
P3 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P3)  # the P3 fixtures (real adapter, loaded suites); its tests do not run

from app.target_connectors.isolated_real_tool_backend_adapter_contract_tests import (  # noqa: E402
    build_isolated_tool_backend_adapter,
)

FAILURES: list[str] = []
CHECKS = [0]
CODE = "component_lock_mismatch"
DIST_INFO = "inspect_ai-0.3.269.dist-info"


def check(criterion_id: str, description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


# --------------------------------------------------------------------------- independent facts


def _locked() -> dict[str, Any]:
    document = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (package,) = (p for p in document["package"] if p["name"] == "inspect-ai")
    return package


def _canonical_sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _installed_content_digest(dist: metadata.Distribution) -> str:
    rows = list(csv.reader((dist.read_text("RECORD") or "").splitlines()))
    package = sorted((r[0], r[1]) for r in rows if r and r[0].startswith("inspect_ai/"))
    return hashlib.sha256("\n".join(f"{p},{h}" for p, h in package).encode()).hexdigest()


def _expected_entry(eval_log_version: int) -> dict[str, Any]:
    locked = _locked()
    dist = metadata.distribution("inspect-ai")
    return {
        "component_key": "inspect_ai",
        "package_version": locked["version"],
        "image_digest": locked["wheels"][0]["hash"],
        "dependencies": sorted({d["name"] for d in locked["dependencies"]}),
        "configuration_digest": "sha256:"
        + _canonical_sha256(
            {
                "model": "none/none",
                "log_samples": True,
                "display": "none",
                "max_samples": 1,
                "max_tasks": 1,
                "fail_on_error": False,
                "score": True,
            }
        ),
        "supported_api_versions": [f"inspect-eval-log/{eval_log_version}"],
        "source_license_evidence": f"{dist.metadata['License']} ({dist.metadata['License-File']})",
        "qualification_status": "pending",
    }


def _entry() -> dict[str, Any]:
    return lock_mod.build_inspect_lock_entry(lock_mod.verify_installed_inspect_lock())


# --------------------------------------------------------------------------- fault fixtures


class _CallSpy:
    """Delegates every adapter operation to a real adapter and records each call's name."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            return attr(*args, **kwargs)

        return call


@contextmanager
def _patched(
    lock_path: Path | None = None,
    dist: Callable[[], metadata.Distribution] | None = None,
    qualified: dict[str, tuple[str, str]] | None = None,
) -> Iterator[None]:
    saved = (
        lock_mod.UV_LOCK_PATH,
        lock_mod._installed_distribution,
        lock_mod.QUALIFIED_INSPECT_WHEELS,
    )
    if lock_path is not None:
        lock_mod.UV_LOCK_PATH = lock_path
    if dist is not None:
        lock_mod._installed_distribution = dist
    if qualified is not None:
        lock_mod.QUALIFIED_INSPECT_WHEELS = qualified
    try:
        yield
    finally:
        (
            lock_mod.UV_LOCK_PATH,
            lock_mod._installed_distribution,
            lock_mod.QUALIFIED_INSPECT_WHEELS,
        ) = saved


def _lock_copy(tmp: Path, edit: Callable[[str], str] | None = None, raw: str | None = None) -> Path:
    path = tmp / f"uv-{len(list(tmp.iterdir()))}.lock"
    text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    path.write_text(raw if raw is not None else edit(text) if edit else text, encoding="utf-8")
    return path


def _inspect_block_edit(old: str, new: str) -> Callable[[str], str]:
    """Edits only the `inspect-ai` package block of uv.lock."""

    def edit(text: str) -> str:
        start = text.index('[[package]]\nname = "inspect-ai"\n')
        end = text.index("[[package]]", start + 1)
        block = text[start:end]
        assert old in block, old
        return text[:start] + block.replace(old, new, 1) + text[end:]

    return edit


def _fake_site(tmp: Path, edit: Callable[[Path], object] | None = None) -> Callable[[], Any]:
    """A site directory whose dist-info is a copy of the installed one and whose package files
    are symlinks to the installed files; `edit` then alters it."""
    real = metadata.distribution("inspect-ai")
    real_site = Path(str(real.locate_file("")))
    site = Path(tempfile.mkdtemp(dir=tmp))
    shutil.copytree(real_site / DIST_INFO, site / DIST_INFO)
    for row in csv.reader((real.read_text("RECORD") or "").splitlines()):
        if row and row[0].startswith("inspect_ai/"):
            target = site / row[0]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(real_site / row[0])
    if edit is not None:
        edit(site)
    dist = metadata.PathDistribution(site / DIST_INFO)
    return lambda: dist


def _rewrite(site: Path, name: str, edit: Callable[[str], str]) -> None:
    path = site / DIST_INFO / name
    path.write_text(edit(path.read_text(encoding="utf-8")), encoding="utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _replace_file(site: Path, rel: str, data: bytes) -> None:
    target = site / rel
    target.unlink()
    target.write_bytes(data)


def _set_record_hash(site: Path, rel: str, value: str) -> None:
    def edit(text: str) -> str:
        return re.sub(rf"^{re.escape(rel)},[^,]*,", f"{rel},{value},", text, count=1, flags=re.M)

    _rewrite(site, "RECORD", edit)


def _rehash(site: Path, rel: str, data: bytes) -> None:
    """Replaces an installed file and rewrites its RECORD row to match: RECORD-consistent, but
    no longer the locked wheel's content."""
    _replace_file(site, rel, data)
    _set_record_hash(site, rel, "sha256=" + _b64(data))


def _not_found() -> Any:
    raise metadata.PackageNotFoundError("inspect-ai")


def _bridge_code(spy: _CallSpy) -> tuple[str, str]:
    try:
        P3._run(spy, P3._case_set())
    except BridgeError as exc:
        return exc.code, str(exc)
    except BaseException as exc:  # noqa: BLE001
        return f"OTHER:{type(exc).__name__}", str(exc)
    return "NO_RAISE", ""


# --------------------------------------------------------------------------- tests


def test_entry_matches_the_frozen_schema() -> None:
    schema = load_json(COMPONENT_LOCK_SCHEMA_PATH)
    definition = schema["$defs"]["componentVersionLock"]
    entry = _entry()
    errors = validate_instance(entry, definition, schema)
    check("SCHEMA", f"the inspect_ai entry is a valid componentVersionLock: {errors}", errors == [])
    for field, value in (
        ("image_digest", None),
        ("image_digest", "latest"),
        ("package_version", "latest"),
        ("configuration_digest", "sha256:short"),
        ("supported_api_versions", []),
        ("qualification_status", "certified"),
    ):
        mutated = {**entry, field: value}
        check(
            "SCHEMA",
            f"an entry with {field}={value!r} is not a valid componentVersionLock",
            validate_instance(mutated, definition, schema) != [],
        )
    check(
        "SCHEMA",
        "an entry with an extra property is not a valid componentVersionLock",
        validate_instance({**entry, "inspect_ai_lock_sha256": "x"}, definition, schema) != [],
    )


def test_entry_values_are_independently_recomputed() -> None:
    adapter = build_isolated_tool_backend_adapter()
    result = P3._run(adapter, P3._case_set())
    log = read_eval_log(result.log_path)
    expected = _expected_entry(log.version)
    entry = _entry()
    check("VALUES", f"the entry equals the independent recompute: {entry}", entry == expected)
    locked = _locked()
    dist = metadata.distribution("inspect-ai")
    check(
        "VALUES",
        "uv.lock, the installed metadata and the entry agree on 0.3.269 with one locked wheel",
        locked["version"] == dist.version == entry["package_version"] == "0.3.269"
        and len(locked["wheels"]) == 1,
    )
    check(
        "VALUES",
        "the qualified wheel table maps the locked wheel sha256 to the installed-content digest",
        lock_mod.QUALIFIED_INSPECT_WHEELS
        == {
            locked["wheels"][0]["hash"].removeprefix("sha256:"): (
                dist.version,
                _installed_content_digest(dist),
            )
        },
    )
    check(
        "VALUES",
        "the configuration digest is of the configuration the run actually used",
        log.eval.model == "none/none"
        and log.eval.config.max_samples == 1
        and log.eval.config.max_tasks == 1
        and log.eval.config.fail_on_error is False
        and log.version == 2,
    )
    with tempfile.TemporaryDirectory() as tmp:

        def plant_byte_code(site: Path) -> None:
            (site / "inspect_ai" / "__pycache__").mkdir(exist_ok=True)
            (site / "inspect_ai" / "__pycache__" / "planted.pyc").write_bytes(b"x")

        planted = _fake_site(Path(tmp), plant_byte_code)
        with _patched(dist=planted):
            check(
                "VALUES",
                "a copied site with every installed file (byte-code cache aside) verifies the same",
                lock_mod.build_inspect_lock_entry(lock_mod.verify_installed_inspect_lock())
                == expected,
            )


def test_bridge_refuses_before_any_adapter_call() -> None:
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        locks = tmp / "locks"
        locks.mkdir()
        sites = tmp / "sites"
        sites.mkdir()
        wheel_hash = _locked()["wheels"][0]["hash"]
        flipped = wheel_hash[:-1] + ("0" if wheel_hash[-1] != "0" else "1")
        one_file = "inspect_ai/__init__.py"
        init_bytes = (
            Path(str(metadata.distribution("inspect-ai").locate_file(""))) / one_file
        ).read_bytes()

        wheel = wheel_hash.removeprefix("sha256:")
        version, content = lock_mod.QUALIFIED_INSPECT_WHEELS[wheel]
        cases: list[tuple[str, str, dict[str, Any]]] = [
            (
                "a qualified version that differs only by whitespace is not the locked version",
                "locked version",
                {"qualified": {wheel: (version + " ", content)}},
            ),
            (
                "an installed version that differs from the qualified one only by whitespace",
                "installed version",
                {
                    "qualified": {wheel: (version + " ", content)},
                    "lock_path": _lock_copy(
                        locks,
                        _inspect_block_edit('version = "0.3.269"', 'version = "0.3.269 "'),
                    ),
                },
            ),
            (
                "a qualified content digest that differs only by case is a different digest",
                "installed content",
                {"qualified": {wheel: (version, content.upper())}},
            ),
            (
                "a RECORD row whose algorithm is spelled SHA256",
                "installed file differs from RECORD",
                {
                    "dist": _fake_site(
                        sites,
                        lambda s: _set_record_hash(s, one_file, "SHA256=" + _b64(init_bytes)),
                    )
                },
            ),
            (
                "installed version differs from the locked version",
                "installed version",
                {
                    "dist": _fake_site(
                        sites,
                        lambda s: _rewrite(
                            s, "METADATA", lambda t: t.replace("0.3.269", "0.3.270", 1)
                        ),
                    )
                },
            ),
            (
                "locked wheel hash differs",
                "locked wheel not qualified",
                {"lock_path": _lock_copy(locks, _inspect_block_edit(wheel_hash, flipped))},
            ),
            (
                "locked version differs",
                "locked version",
                {
                    "lock_path": _lock_copy(
                        locks, _inspect_block_edit('version = "0.3.269"', 'version = "0.3.270"')
                    )
                },
            ),
            (
                "uv.lock inspect-ai entry missing",
                "uv.lock inspect-ai entry count",
                {
                    "lock_path": _lock_copy(
                        locks, _inspect_block_edit('name = "inspect-ai"', 'name = "inspect-ai-x"')
                    )
                },
            ),
            (
                "uv.lock inspect-ai entry duplicated",
                "uv.lock inspect-ai entry count",
                {
                    "lock_path": _lock_copy(
                        locks,
                        lambda t: t + '\n[[package]]\nname = "inspect-ai"\nversion = "0.3.269"\n',
                    )
                },
            ),
            (
                "uv.lock unparseable",
                "uv.lock unreadable",
                {"lock_path": _lock_copy(locks, raw="[[package]\nname = ")},
            ),
            ("uv.lock missing", "uv.lock unreadable", {"lock_path": tmp / "absent.lock"}),
            (
                "uv.lock has no package table",
                "uv.lock has no package table",
                {"lock_path": _lock_copy(locks, raw='version = 1\npackage = "x"\n')},
            ),
            (
                "uv.lock inspect-ai has two wheels",
                "uv.lock inspect-ai wheel count",
                {
                    "lock_path": _lock_copy(
                        locks,
                        _inspect_block_edit(
                            "wheels = [\n", f'wheels = [\n    {{ hash = "{wheel_hash}" }},\n'
                        ),
                    )
                },
            ),
            (
                "uv.lock inspect-ai has no wheel",
                "uv.lock inspect-ai wheel count",
                {
                    "lock_path": _lock_copy(
                        locks, _inspect_block_edit("wheels = [", "wheels_absent = [")
                    )
                },
            ),
            (
                "uv.lock inspect-ai wheel hash is not sha256",
                "uv.lock inspect-ai wheel hash",
                {
                    "lock_path": _lock_copy(
                        locks,
                        _inspect_block_edit(
                            f'hash = "{wheel_hash}"', f'hash = "md5:{wheel_hash[7:]}"'
                        ),
                    )
                },
            ),
            (
                "uv.lock inspect-ai dependencies malformed",
                "uv.lock inspect-ai dependencies",
                {
                    "lock_path": _lock_copy(
                        locks,
                        _inspect_block_edit(
                            '{ name = "agent-client-protocol" }', '{ named = "x" }'
                        ),
                    )
                },
            ),
            (
                "installed distribution not found",
                "installed metadata unreadable",
                {"dist": _not_found},
            ),
            (
                "installed METADATA unreadable",
                "installed version",
                {"dist": _fake_site(sites, lambda s: (s / DIST_INFO / "METADATA").unlink())},
            ),
            (
                "installed RECORD unreadable",
                "installed RECORD unreadable",
                {"dist": _fake_site(sites, lambda s: (s / DIST_INFO / "RECORD").unlink())},
            ),
            (
                "installed license metadata missing",
                "installed license metadata",
                {
                    "dist": _fake_site(
                        sites,
                        lambda s: _rewrite(
                            s, "METADATA", lambda t: t.replace("License: MIT License\n", "", 1)
                        ),
                    )
                },
            ),
            (
                "installed RECORD lists no package file",
                "installed RECORD lists no package file",
                {
                    "dist": _fake_site(
                        sites,
                        lambda s: _rewrite(
                            s,
                            "RECORD",
                            lambda t: "\n".join(
                                line
                                for line in t.splitlines()
                                if not line.startswith("inspect_ai/")
                            ),
                        ),
                    )
                },
            ),
            (
                "an installed file differs from RECORD",
                "installed file differs from RECORD",
                {
                    "dist": _fake_site(
                        sites, lambda s: _replace_file(s, one_file, init_bytes + b"#")
                    )
                },
            ),
            (
                "a RECORD row uses another algorithm",
                "installed file differs from RECORD",
                {
                    "dist": _fake_site(
                        sites,
                        lambda s: _set_record_hash(s, one_file, "sha512=" + _b64(init_bytes)),
                    )
                },
            ),
            (
                "an installed file is missing",
                "installed file missing",
                {"dist": _fake_site(sites, lambda s: (s / one_file).unlink())},
            ),
            (
                "an unrecorded module is planted in the package",
                "unrecorded file in the installed package",
                {
                    "dist": _fake_site(
                        sites, lambda s: (s / "inspect_ai" / "planted.py").write_text("x = 1\n")
                    )
                },
            ),
            (
                "installed files match a rewritten RECORD, not the locked wheel",
                "installed content",
                {
                    "dist": _fake_site(
                        sites,
                        lambda s: _rehash(s, one_file, init_bytes + b"#"),
                    )
                },
            ),
        ]
        for label, detail, patch in cases:
            spy = _CallSpy(build_isolated_tool_backend_adapter())
            with _patched(**patch):
                code, message = _bridge_code(spy)
            check(
                "REFUSE",
                f"{label}: refused {CODE} ({detail}) before any adapter call, got {code} "
                f"{message!r} after {spy.calls}",
                code == CODE and message == f"{CODE}: {detail}" and spy.calls == [],
            )


def test_normal_run_records_the_lock_digest() -> None:
    spy = _CallSpy(build_isolated_tool_backend_adapter())
    result = P3._run(spy, P3._case_set())
    expected = _canonical_sha256(_expected_entry(read_eval_log(result.log_path).version))
    check(
        "RECORD",
        "a normal run calls the adapter and returns the lock digest of the verified entry",
        spy.calls[:1] == ["describe"]
        and result.inspect_ai_lock_sha256 == expected
        and lock_mod.lock_entry_sha256(_entry()) == expected,
    )
    compat = dict(compatibility_tuple(result))
    check(
        "RECORD",
        f"the compatibility tuple carries inspect_ai_lock_sha256 = the recompute: {compat}",
        compat.get("inspect_ai_lock_sha256") == expected
        and compat.get("inspect_version") == "0.3.269",
    )


def _git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith("GIT_")}


def test_git_environment_is_what_the_child_inherits() -> None:
    git = shutil.which("git") or "/usr/bin/git"
    repo = Path(tempfile.mkdtemp(prefix="p6-repo-"))
    subprocess.run(
        [git, "init", "-q", str(repo)],
        check=True,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    )
    seen: list[str | None] = []

    def lookup() -> None:
        try:
            subprocess.run([git, "rev-parse", "--short", "HEAD"], capture_output=True)
        except Exception:  # noqa: BLE001
            pass

    def putenv_git_dir(_r: Any) -> None:
        os.putenv("GIT_DIR", str(repo / ".git"))
        try:
            seen.append(os.environ.get("GIT_DIR"))  # os.environ still shows the pinned value
            lookup()
        finally:
            os.putenv("GIT_DIR", os.devnull)

    def plain_lookup(_r: Any) -> None:
        lookup()

    got = _bridge_code(P3._Spy(build_isolated_tool_backend_adapter(), on_invoke=putenv_git_dir))[0]
    check(
        "ADV-1",
        f"os.putenv('GIT_DIR') during a run (os.environ unchanged: {seen}) -> the git lookup is "
        f"refused, got {got}",
        got == "outbound_call_blocked" and bool(seen) and set(seen) == {os.devnull},
    )
    os.putenv("GIT_EXEC_PATH", str(repo))
    try:
        got = _bridge_code(P3._Spy(build_isolated_tool_backend_adapter(), on_invoke=plain_lookup))[
            0
        ]
    finally:
        os.unsetenv("GIT_EXEC_PATH")
    check(
        "ADV-1",
        f"a GIT_* variable put into the process environment before the run, invisible to "
        f"os.environ, refuses the git lookup, got {got}",
        got == "outbound_call_blocked" and "GIT_EXEC_PATH" not in os.environ,
    )
    saved = bridge._C_ENVIRON
    bridge._C_ENVIRON = None
    try:
        got = _bridge_code(P3._Spy(build_isolated_tool_backend_adapter(), on_invoke=plain_lookup))[
            0
        ]
    finally:
        bridge._C_ENVIRON = saved
    check(
        "ADV-1",
        f"where the process environment cannot be read, no git lookup is allowed, got {got}",
        got == "outbound_call_blocked",
    )
    got = _bridge_code(P3._Spy(build_isolated_tool_backend_adapter(), on_invoke=plain_lookup))[0]
    check(
        "ADV-1",
        f"the same lookup in the pinned environment is allowed, got {got}",
        got == "NO_RAISE",
    )


def test_pinned_git_path_is_matched_exactly() -> None:
    """The pinned git executable is compared as resolved, not case- or space-folded: a pinned git
    at a mixed-case path is allowed exactly there."""
    real = shutil.which("git") or "/usr/bin/git"
    copy = Path(tempfile.mkdtemp(prefix="P6-Pinned-Git-")) / "git"
    shutil.copy2(real, copy)
    path = os.environ.get("PATH", "")

    def lookup(_r: Any) -> None:
        subprocess.run([str(copy), "rev-parse", "--short", "HEAD"], capture_output=True)

    saved = bridge._PINNED_GIT
    bridge._PINNED_GIT = os.path.realpath(copy)
    os.environ["PATH"] = f"{copy.parent}{os.pathsep}{path}"  # Inspect's own lookups use it too
    try:
        got = _bridge_code(P3._Spy(build_isolated_tool_backend_adapter(), on_invoke=lookup))[0]
    finally:
        bridge._PINNED_GIT = saved
        os.environ["PATH"] = path
    check(
        "ADV-2",
        f"the pinned git at a mixed-case path runs Inspect's lookup, got {got}",
        got == "NO_RAISE",
    )
    got = _bridge_code(P3._Spy(build_isolated_tool_backend_adapter(), on_invoke=lookup))[0]
    check(
        "ADV-2",
        f"the same copy is refused while it is not the pinned git, got {got}",
        got == "outbound_call_blocked",
    )


def test_concurrent_guards_share_one_pinned_git_environment() -> None:
    pinned = dict(bridge._GIT_RUN_ENVIRONMENT)
    os.environ["GIT_P6_CALLER"] = "caller"
    caller = _git_env()
    first, second = bridge._NetworkGuard(), bridge._NetworkGuard()
    first.__enter__()
    second.__enter__()
    during_both = (_git_env(), bridge._inherited_git_environment())
    first.__exit__(None, None, None)
    after_first = (_git_env(), bridge._inherited_git_environment())
    second.__exit__(None, None, None)
    after_last = _git_env()
    check(
        "ADV-3",
        f"two concurrent runs see the pinned git environment: {during_both}",
        during_both == (pinned, pinned),
    )
    check(
        "ADV-3",
        f"the first run out leaves the pinned environment for the run still active: {after_first}",
        after_first == (pinned, pinned),
    )
    check(
        "ADV-3",
        "the last run out restores the caller's GIT_* variables exactly",
        after_last == caller,
    )
    os.environ.pop("GIT_P6_CALLER", None)
    with bridge._NetworkGuard():
        pass
    check(
        "ADV-3",
        "a later run restores the environment as it was then, not an earlier caller's",
        "GIT_P6_CALLER" not in os.environ
        and _git_env() == {k: v for k, v in caller.items() if k != "GIT_P6_CALLER"},
    )


def main() -> None:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    if FAILURES:
        print(f"FTF-R004-P6 inspect component lock: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"FTF-R004-P6 inspect component lock: all {CHECKS[0]} checks passed")


if __name__ == "__main__":
    main()
