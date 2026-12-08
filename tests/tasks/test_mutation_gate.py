#!/usr/bin/env python3
"""Mutation gate (scripts/mutation_gate.py) -- negative-test proof.

The gate exists because relay submissions kept coming back 3-5 times with
tests that stayed GREEN while the protection under test was broken. This file
proves the gate itself is not that kind of test: it builds a tiny throwaway
git repository holding one validator module (apps/api/guard.py, so it sits
under product_truth_check.SOURCE_ROOTS) plus two test scripts, and shows:

* a WEAK test (calls the code, asserts almost nothing) leaves surviving
  mutants and the gate exits 1, naming them;
* a STRONG test (pins every guard, every returned field, the exact-match
  comparison) kills every mutant and the gate exits 0;
* every operator M1-M10 produces at least one mutant on suitable code, each
  mutant is one localized edit that still parses;
* diff mode mutates only functions overlapping the changed hunks, never a
  test file or a file outside SOURCE_ROOTS;
* the target file is byte-identical after every run (including a non-ASCII
  comment), after a TIMEOUT, and after SIGINT/SIGTERM mid-mutant;
* a reviewed allowlist suppresses exactly its entries; a malformed one is a
  usage error (2);
* a dirty target file, an unknown operator, a file outside SOURCE_ROOTS and a
  missing --test are refused with exit 2; a baseline-red test exits 1;
* Law 1 on the gate itself: copies of the gate with (a) the SURVIVED verdict
  removed and (b) the restore removed are run through the same weak scenario,
  and this file's own scenario predicate rejects both;
* order per mutant (the command that last failed on a mutant of the same
  function runs first) changes how many commands a KILLED mutant costs and never
  which mutants survive: the survivors of two partial tests are exactly the
  mutants both leave green, every mutant ran exactly the
  commands the documented order gives, a timed-out command and another
  function's or another module's killer are never moved to the front,
  `--fixed-order` never reorders, and ten broken copies of the gate are
  rejected. The survivors are checked against an oracle built outside the
  gate's loop: every generated mutant applied here, every command run on it.

Run directly: python3 tests/tasks/test_mutation_gate.py   (exit 0 = all pass)
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from scripts import mutation_gate as mg  # noqa: E402

GATE = ROOT / "scripts" / "mutation_gate.py"
CID = "MUTATION-GATE"
FAILURES: list[str] = []
PY = f'"{sys.executable}"'


def check(criterion_id: str, description: str, condition: bool) -> None:
    if not condition:
        FAILURES.append(f"FAIL [{criterion_id}] {description}")


GUARD_BASE = '''"""Access guard fixture -- \u00fcn\u00efcode keeps restores honest."""

from dataclasses import dataclass


class AccessError(Exception):
    pass


@dataclass
class Result:
    ok: bool = False
    name: str = ""
    level: int = 0
    note: str = "none"


_NORMALIZERS = {
    "trim": lambda v: v.strip(),
    "fold": str.casefold,
}


def normalize(kind, value):
    return _NORMALIZERS[kind](value)


def _validate_name(name):
    if not isinstance(name, str) or not name:
        raise AccessError("name required")


def check_access(name: str, role, roles, allowed: bool):
    # \u00fcn\u00efcode comment, kept verbatim by the splice-based mutator
    _validate_name(name)
    if role not in roles:
        raise AccessError("unknown role")
    if name == "admin" and allowed:
        return {"ok": True, "name": name, "level": 2}
    return Result(ok=True, name=name, level=1, note=f"role {role}")
'''

# Feature branch change: only check_access gains a deny branch.
GUARD = GUARD_BASE.replace(
    '    return Result(ok=True, name=name, level=1, note=f"role {role}")\n',
    "    if not allowed:\n"
    '        return {"ok": False, "name": name, "level": 0}\n'
    '    return Result(ok=True, name=name, level=1, note=f"role {role}")\n',
)

TEST_PRELUDE = """import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "apps" / "api"))
from guard import AccessError, Result, _validate_name, check_access, normalize

def raises(fn, *a):
    try:
        fn(*a)
    except AccessError:
        return True
    return False
"""

WEAK_TEST = (
    TEST_PRELUDE
    + """
assert check_access("bob", "r", {"r"}, True) is not None
assert check_access("admin", "r", {"r"}, True)
"""
)

STRONG_TEST = (
    TEST_PRELUDE
    + """
R = {"r"}
assert raises(_validate_name, "")
assert raises(_validate_name, 5)
assert not raises(_validate_name, "bob")
assert raises(check_access, "", "r", R, True)
assert raises(check_access, "bob", "x", R, True)
assert raises(check_access, "bob", "R", R, True)
assert raises(check_access, "bob", " r", R, True)
assert check_access("admin", "r", R, True) == {"ok": True, "name": "admin", "level": 2}
assert check_access("admin", "r", R, False) == {"ok": False, "name": "admin", "level": 0}
assert check_access("bob", "r", R, False) == {"ok": False, "name": "bob", "level": 0}
assert check_access("bob", "r", R, True) == Result(ok=True, name="bob", level=1, note="role r")
assert check_access("Admin", "r", R, True) == Result(True, "Admin", 1, "role r")
assert check_access(" admin", "r", R, True) == Result(True, " admin", 1, "role r")
assert normalize("trim", " a ") == "a"
assert normalize("fold", "Stra\u00dfe") == "strasse"
"""
)

SLOW_WHEN_MUTATED = """import hashlib, sys, time
from pathlib import Path
src = Path(__file__).resolve().parent.parent / "apps" / "api" / "guard.py"
if hashlib.sha256(src.read_bytes()).hexdigest() != sys.argv[1]:
    time.sleep(60)
"""


def _git(repo: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
    )
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def make_repo(base: Path) -> Path:
    """main = GUARD_BASE; HEAD (branch feature) = GUARD + tests + an out-of-roots file."""
    repo = base / "repo"
    (repo / "apps" / "api").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "tools").mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "main")
    (repo / "apps" / "api" / "guard.py").write_text(GUARD_BASE, encoding="utf-8")
    (repo / "tests" / "test_weak.py").write_text(WEAK_TEST, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "apps" / "api" / "guard.py").write_text(GUARD, encoding="utf-8")
    (repo / "tests" / "test_weak.py").write_text(WEAK_TEST + "\n# touched\n", encoding="utf-8")
    (repo / "tests" / "test_strong.py").write_text(STRONG_TEST, encoding="utf-8")
    (repo / "tests" / "slow_when_mutated.py").write_text(SLOW_WHEN_MUTATED, encoding="utf-8")
    (repo / "tools" / "helper.py").write_text(
        "def f(x):\n    if x:\n        raise ValueError(x)\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feature")
    return repo


def run_gate(repo: Path, *args: str, gate: Path = GATE) -> tuple[int, str, dict]:
    out_json = repo.parent / "out.json"
    out_json.unlink(missing_ok=True)
    proc = subprocess.run(
        [sys.executable, str(gate), *args, "--json", str(out_json)],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=600,
    )
    data = json.loads(out_json.read_text()) if out_json.exists() else {}
    return proc.returncode, proc.stdout + proc.stderr, data


def guard_bytes(repo: Path) -> bytes:
    return (repo / "apps" / "api" / "guard.py").read_bytes()


def tree_clean(repo: Path) -> bool:
    return _git(repo, "status", "--porcelain", "--untracked-files=no").strip() == ""


def weak_scenario_ok(repo: Path, code: int, out: str, data: dict) -> bool:
    """What a correct gate must do on the weak test: fail, name survivors, restore."""
    survivors = [m for m in data.get("mutants", []) if m["status"] == "SURVIVED"]
    return (
        code == 1
        and len(survivors) > 0
        and "SURVIVED" in out
        and guard_bytes(repo) == GUARD.encode()
        and tree_clean(repo)
    )


WEAK = f"{PY} tests/test_weak.py"
STRONG = f"{PY} tests/test_strong.py"
FILES = ["--files", "apps/api/guard.py"]


def test_every_operator_generates_a_localized_parseable_mutant() -> None:
    src = GUARD.encode()
    mutants = mg.generate_mutants("apps/api/guard.py", src, None)
    by_op = {op: [m for m in mutants if m.operator == op] for op in mg.OPERATORS}
    for op in mg.OPERATORS:
        check(CID, f"operator {op} generates at least one mutant on the fixture", bool(by_op[op]))
    for m in mutants:
        mutated = m.apply(src)
        check(CID, f"{m.operator}@{m.line} changes the source", mutated != src)
        check(
            CID,
            f"{m.operator}@{m.line} keeps the bytes before the splice",
            mutated[: m.start] == src[: m.start],
        )
        check(
            CID,
            f"{m.operator}@{m.line} keeps the bytes after the splice",
            mutated[m.start + len(m.replacement) :] == src[m.end :],
        )
        try:
            compile(mutated, "guard.py", "exec")
        except SyntaxError:
            check(CID, f"{m.operator}@{m.line} mutant parses", False)
    summaries = {m.operator: [x.summary for x in by_op[m.operator]] for m in mutants}
    check(CID, "M1 turns `raise` into `pass`", any("-> pass" in s for s in summaries["M1"]))
    check(CID, "M2 bypasses a guard with `if False`", any("if False" in s for s in summaries["M2"]))
    check(
        CID,
        "M4 flips `not in` to `in`",
        any("role not in roles" in s and "(role in roles)" in s for s in summaries["M4"]),
    )
    check(
        CID,
        "M9 wraps the compared Name in .strip().lower()",
        any("name.strip().lower()" in s for s in summaries["M9"]),
    )
    check(
        CID,
        "M10 reaches a lambda in a module-level table (.strip() -> .lstrip())",
        any("<lambda@" in m.function and "lstrip" in m.summary for m in by_op["M10"]),
    )
    check(
        CID,
        "M10 swaps a bare str.casefold table entry for str.lower",
        any("str.casefold -> str.lower" in m.summary for m in by_op["M10"]),
    )
    check(
        CID,
        "M9 also normalizes the probe of a membership test (`role not in roles`)",
        any("role -> role.strip().lower()" in s for s in summaries["M9"]),
    )
    check(
        CID,
        "M6 drops the _validate_name(...) call",
        any("_validate_name" in s for s in summaries["M6"]),
    )
    check(CID, "M8 drops a constructor keyword", any("drop Result(" in s for s in summaries["M8"]))
    m3 = [m for m in by_op["M3"] if m.function == "_validate_name"]
    check(
        CID,
        "M3 inserts an early `return None` into the raising validator",
        bool(m3) and b"return None" in m3[0].replacement,
    )
    sub = mg.generate_mutants("apps/api/guard.py", src, None, ("M1",))
    check(CID, "--operators restricts generation", {m.operator for m in sub} == {"M1"})


def test_weak_test_reports_survivors_and_fails(repo: Path) -> None:
    code, out, data = run_gate(repo, *FILES, "--test", WEAK)
    check(
        CID,
        f"weak test: gate exits 1 with survivors listed (got {code})",
        weak_scenario_ok(repo, code, out, data),
    )
    survived_ops = {m["operator"] for m in data.get("mutants", []) if m["status"] == "SURVIVED"}
    for op in ("M1", "M6", "M9"):
        check(
            CID,
            f"weak test lets a {op} mutant survive (the gap the verifier keeps finding)",
            op in survived_ops,
        )


def test_strong_test_kills_every_mutant(repo: Path) -> None:
    code, out, data = run_gate(repo, *FILES, "--test", WEAK, "--test", STRONG)
    statuses = [m["status"] for m in data.get("mutants", [])]
    check(CID, f"strong test: gate exits 0 (got {code}): {out[-1500:]}", code == 0)
    check(CID, "strong test: every mutant KILLED", bool(statuses) and set(statuses) == {"KILLED"})
    check(
        CID,
        "strong run covered all ten operators",
        {m["operator"] for m in data.get("mutants", [])} == set(mg.OPERATORS),
    )
    check(
        CID, "strong run: guard.py byte-identical afterwards", guard_bytes(repo) == GUARD.encode()
    )
    check(CID, "strong run: git tree clean afterwards", tree_clean(repo))


def test_diff_mode_targets_only_changed_functions(repo: Path) -> None:
    code, out, data = run_gate(repo, "--base", "main", "--test", WEAK, "--dry-run")
    funcs = {m["function"] for m in data.get("mutants", [])}
    check(CID, f"diff mode dry-run exits 0 (got {code}): {out[-800:]}", code == 0)
    check(
        CID,
        "diff mode targets only apps/api/guard.py (not tests/, not tools/)",
        list(data.get("targets", {})) == ["apps/api/guard.py"],
    )
    check(CID, f"diff mode mutates only check_access (got {funcs})", funcs == {"check_access"})
    lines = set(data.get("targets", {}).get("apps/api/guard.py", []))
    deny = GUARD.splitlines().index("    if not allowed:") + 1
    check(
        CID,
        f"diff mode records the changed hunk lines (got {sorted(lines)})",
        {deny, deny + 1} <= lines and deny - 2 not in lines,
    )
    code, out, _ = run_gate(repo, "--base", "HEAD", "--test", WEAK)
    check(
        CID,
        "no changed production function -> exit 0 with a clear message",
        code == 0 and "nothing to mutate" in out,
    )


def test_allowlist_suppresses_exactly_its_entries(repo: Path) -> None:
    _, _, data = run_gate(repo, *FILES, "--test", WEAK)
    survivors = [m for m in data.get("mutants", []) if m["status"] == "SURVIVED"]
    entries = [
        {
            "file": m["file"],
            "function": m["function"],
            "operator": m["operator"],
            "line": m["line"],
            "reason": "reviewed in test",
        }
        for m in survivors
    ]
    if not entries:
        check(CID, "allowlist test needs the weak run's survivors -- the gate reported none", False)
        return
    allow = repo.parent / "allow.yaml"
    allow.write_text(json.dumps({"entries": entries}), encoding="utf-8")  # JSON is YAML
    code, out, data2 = run_gate(repo, *FILES, "--test", WEAK, "--allowlist", str(allow))
    marked = [m for m in data2.get("mutants", []) if m["allowlisted"]]
    check(CID, f"full allowlist: gate exits 0 (got {code})", code == 0)
    check(
        CID,
        "full allowlist: survivors still reported, marked allowlisted",
        len(marked) == len(survivors) > 0 and "SURVIVED-allowlisted" in out,
    )

    # An entry keys on (file, function, operator, line); two survivors can share one key.
    def key(e: dict) -> tuple:
        return (e["file"], e["function"], e["operator"], e["line"])

    dropped = key(entries[0])
    allow.write_text(
        json.dumps({"entries": [e for e in entries if key(e) != dropped]}), encoding="utf-8"
    )
    code, _, data3 = run_gate(repo, *FILES, "--test", WEAK, "--allowlist", str(allow))
    unlisted = [
        m for m in data3.get("mutants", []) if m["status"] == "SURVIVED" and not m["allowlisted"]
    ]
    expected = [m for m in survivors if key(m) == dropped]
    check(
        CID,
        "partial allowlist: exactly the survivors of the dropped entry still fail the gate",
        code == 1
        and len(unlisted) == len(expected) >= 1
        and {key(m) for m in unlisted} == {dropped},
    )
    allow.write_text(json.dumps({"entries": [dict(entries[0], reason="")]}), encoding="utf-8")
    code, out, _ = run_gate(repo, *FILES, "--test", WEAK, "--allowlist", str(allow))
    check(CID, "allowlist entry without a reason is a usage error (2)", code == 2)
    real = ROOT / mg.DEFAULT_ALLOWLIST
    committed = mg.load_allowlist(ROOT, mg.DEFAULT_ALLOWLIST) if real.is_file() else None
    check(CID, "the committed allowlist exists and parses", committed is not None)
    for i, e in enumerate(committed or []):
        where = f"committed allowlist entry {i} ({e.get('file')}:{e.get('line')})"
        # A Control-plane ruling on a survivor in a file that only exists on an open [relay] PR's
        # branch carries `pending_pr: <n>` (a [relay] PR may not edit this file, and the
        # mutation gate runs only on [relay] PRs, so the entry must land on main first). The
        # existence check applies as soon as the file exists on main.
        pending = e.get("pending_pr")
        if isinstance(pending, int) and not isinstance(pending, bool) and pending > 0:
            if not (ROOT / e["file"]).is_file():
                continue
        check(CID, f"{where} names an existing production file", (ROOT / e["file"]).is_file())
        check(CID, f"{where} is inside the mutation roots", mg.under_source_roots(e["file"]))
        # Pinned to a line, so the entry goes stale and the survivor resurfaces if the code moves.
        check(CID, f"{where} is pinned to an exact line", isinstance(e.get("line"), int))
        check(CID, f"{where} explains why the mutant is equivalent", len(e["reason"]) >= 40)
    check(CID, "guard.py byte-identical after allowlist runs", guard_bytes(repo) == GUARD.encode())


def test_refusals_and_usage_errors(repo: Path) -> None:
    path = repo / "apps" / "api" / "guard.py"
    dirty = GUARD + "# uncommitted edit\n"
    path.write_text(dirty, encoding="utf-8")
    code, out, _ = run_gate(repo, *FILES, "--test", WEAK)
    check(CID, f"dirty target refused with exit 2 (got {code})", code == 2)
    check(CID, "dirty refusal says why", "uncommitted" in out)
    check(CID, "dirty target left exactly as the user had it", path.read_text() == dirty)
    _git(repo, "checkout", "--", "apps/api/guard.py")
    code, _, _ = run_gate(repo, "--files", "tools/helper.py", "--test", WEAK)
    check(CID, "file outside SOURCE_ROOTS refused with exit 2", code == 2)
    code, _, _ = run_gate(repo, *FILES, "--test", WEAK, "--operators", "M1,M42")
    check(CID, "unknown operator refused with exit 2", code == 2)
    proc = subprocess.run([sys.executable, str(GATE), *FILES], cwd=repo, capture_output=True)
    check(CID, "missing --test is a usage error (2)", proc.returncode == 2)
    code, out, _ = run_gate(repo, *FILES, "--test", f'{PY} -c "raise SystemExit(1)"')
    check(CID, "baseline-red tests exit 1, never a pass", code == 1 and "BASELINE RED" in out)
    check(
        CID, "tree clean after refusals", tree_clean(repo) and guard_bytes(repo) == GUARD.encode()
    )


def test_timeout_counts_as_killed_and_restores(repo: Path) -> None:
    digest = hashlib.sha256(GUARD.encode()).hexdigest()
    slow = f"{PY} tests/slow_when_mutated.py {digest}"
    t0 = time.monotonic()
    code, out, data = run_gate(
        repo, *FILES, "--test", slow, "--timeout", "2", "--operators", "M1", "--max-mutants", "1"
    )
    elapsed = time.monotonic() - t0
    statuses = [m["status"] for m in data.get("mutants", [])]
    check(CID, f"timeout mutant reported TIMEOUT (got {statuses})", statuses == ["TIMEOUT"])
    check(CID, f"timeout counts as killed -> exit 0 (got {code})", code == 0)
    check(CID, f"timed-out process group is killed promptly ({elapsed:.1f}s)", elapsed < 30)
    check(CID, "guard.py restored after a timeout", guard_bytes(repo) == GUARD.encode())


def _interrupt(repo: Path, sig: int) -> None:
    digest = hashlib.sha256(GUARD.encode()).hexdigest()
    slow = f"{PY} tests/slow_when_mutated.py {digest}"
    path = repo / "apps" / "api" / "guard.py"
    proc = subprocess.Popen(
        [sys.executable, str(GATE), *FILES, "--test", slow, "--operators", "M1"],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + 30
    mutated_seen = False
    while time.monotonic() < deadline:
        if path.read_bytes() != GUARD.encode():
            mutated_seen = True
            break
        time.sleep(0.05)
    time.sleep(0.3)
    proc.send_signal(sig)
    try:
        proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
    name = signal.Signals(sig).name
    check(CID, f"{name}: a mutant was on disk when the signal arrived", mutated_seen)
    check(CID, f"{name}: gate exits 130 (got {proc.returncode})", proc.returncode == 130)
    check(
        CID, f"{name}: guard.py byte-identical after interrupt", path.read_bytes() == GUARD.encode()
    )
    check(CID, f"{name}: git tree clean after interrupt", tree_clean(repo))


def test_interrupt_restores_tree(repo: Path) -> None:
    _interrupt(repo, signal.SIGINT)
    _interrupt(repo, signal.SIGTERM)


INDIRECT_STRONG = f"{PY} tests/test_indirect_strong.py"
_DIRECT_IMPORT = "from guard import AccessError, Result, _validate_name, check_access, normalize\n"
_INDIRECT_IMPORT = (
    "import importlib\n"
    '_m = importlib.import_module("gu" + "ard")\n'
    "AccessError, Result, _validate_name = _m.AccessError, _m.Result, _m._validate_name\n"
    "check_access, normalize = _m.check_access, _m.normalize\n"
)


def _write_indirect_strong(repo: Path) -> Path:
    """The strong test, loading the module without ever naming it."""
    check(CID, "fixture: the direct import is in the strong test", _DIRECT_IMPORT in STRONG_TEST)
    path = repo / "tests" / "test_indirect_strong.py"
    path.write_text(STRONG_TEST.replace(_DIRECT_IMPORT, _INDIRECT_IMPORT), encoding="utf-8")
    return path


def test_a_mutant_runs_against_the_tests_that_reference_its_module(repo: Path) -> None:
    # A pull request touching many modules must not run every suite against every mutant, and a
    # suite that never references a module is not evidence for it. Narrowing may only ADD
    # survivors: here the indirect strong test kills everything but never names guard.py, while
    # the weak test imports it by name.
    indirect = _write_indirect_strong(repo)
    try:
        code, out, data = run_gate(repo, *FILES, "--test", INDIRECT_STRONG, "--test", WEAK)
        survivors = [m for m in data.get("mutants", []) if m["status"] == "SURVIVED"]
        check(
            CID,
            f"selection: only the referencing test judges the mutant, so survivors remain (got "
            f"{code}, {len(survivors)} survivor(s))",
            code == 1 and bool(survivors) and "tests      1/2 for apps/api/guard.py" in out,
        )
        check(
            CID,
            "selection: no mutant is credited to the test that does not reference the module",
            all(m.get("killed_by") != INDIRECT_STRONG for m in data.get("mutants", [])),
        )
        code, out, data = run_gate(
            repo, *FILES, "--test", INDIRECT_STRONG, "--test", WEAK, "--all-tests-per-mutant"
        )
        statuses = {m["status"] for m in data.get("mutants", [])}
        check(
            CID,
            f"--all-tests-per-mutant runs every test again: all KILLED (got {code}, {statuses})",
            code == 0 and statuses == {"KILLED"},
        )
        check(
            CID, "selection runs leave guard.py byte-identical", guard_bytes(repo) == GUARD.encode()
        )
    finally:
        indirect.unlink()

    ref = mg.references_module
    api = "apps/api/app/datasets/source_s3.py"
    cases = [
        ("repository path", 'P = ROOT / "apps/api/app/datasets/source_s3.py"', api, True),
        ("dotted path", "import apps.api.app.datasets.source_s3 as s", api, True),
        ("API import path", "from app.datasets.source_s3 import X", api, True),
        ("from-package import", "from app.datasets import a, source_s3", api, True),
        (
            "parenthesised import",
            "from app.datasets import (\n    a,\n    source_s3,\n)",
            api,
            True,
        ),
        ("bare name at the API root", "from guard import X", "apps/api/guard.py", True),
        (
            "package path for __init__",
            "import packages.security",
            "packages/security/__init__.py",
            True,
        ),
        ("a longer module name", "import app.datasets.source_s3x", api, False),
        ("another module of the package", "from app.datasets import a", api, False),
    ]
    for label, text, rel, expected in cases:
        check(CID, f"reference rule: {label} -> {expected}", ref(text, rel) is expected)
    check(
        CID,
        "test file read from a command",
        mg.test_file_of("uv run python3 tests/tasks/t.py -x") == "tests/tasks/t.py",
    )
    check(CID, "a command naming no test file has none", mg.test_file_of("make check") is None)
    texts: dict[str, str | None] = {
        "slow": "import pkg.mod",
        "fast": "import pkg.mod",
        "other": "import pkg.x",
        "raw": None,
    }
    secs = {"slow": 9.0, "fast": 1.0, "other": 0.5, "raw": 3.0}
    check(
        CID,
        "referencing tests run fastest first; a command with no test file always runs",
        mg.tests_for("pkg/mod.py", list(texts), texts, secs) == ["fast", "raw", "slow"],
    )
    check(
        CID,
        "no test references the module: every command runs",
        mg.tests_for("pkg/none.py", ["slow", "other"], texts, secs) == ["other", "slow"],
    )


RED_REFERENCING = f"{PY} tests/test_red_referencing.py"


def test_an_unchanged_proof_judges_only_the_modules_it_references(repo: Path) -> None:
    # CI passes the task tests a pull request did not change as --also-test. One that names the
    # mutated module is evidence; one that does not, or is red before any mutation, is not.
    code, out, data = run_gate(repo, *FILES, "--test", WEAK, "--also-test", STRONG)
    statuses = {m["status"] for m in data.get("mutants", [])}
    check(
        CID,
        f"also-test: an unchanged proof naming the module kills the weak test's survivors "
        f"(got {code}, {statuses})",
        code == 0 and statuses == {"KILLED"} and "tests      2/2 for apps/api/guard.py" in out,
    )
    indirect = _write_indirect_strong(repo)
    red = repo / "tests" / "test_red_referencing.py"
    red.write_text("from guard import normalize\nraise SystemExit(1)\n", encoding="utf-8")
    try:
        code, out, data = run_gate(repo, *FILES, "--test", WEAK, "--also-test", INDIRECT_STRONG)
        check(
            CID,
            f"also-test: a proof that never names the module is dropped, survivors stay (got "
            f"{code})",
            weak_scenario_ok(repo, code, out, data)
            and "DROPPED (references no mutated module)" in out
            and all(m.get("killed_by") != INDIRECT_STRONG for m in data.get("mutants", [])),
        )
        # A referencing proof that is red before any mutation is an existing proof this change
        # broke: the gate fails and runs no mutant, also when the change's own test is strong.
        for own in (WEAK, STRONG):
            code, out, data = run_gate(repo, *FILES, "--test", own, "--also-test", RED_REFERENCING)
            check(
                CID,
                f"also-test: a referencing proof red on the unmutated tree fails the gate and no "
                f"mutant is judged (got {code})",
                code == 1
                and "1 ALSO-TEST(S) RED ON THE UNMUTATED TREE" in out
                and RED_REFERENCING in out
                and "BASELINE RED" not in out
                and not [
                    m for m in data.get("mutants", []) if m["status"] in ("KILLED", "SURVIVED")
                ]
                and guard_bytes(repo) == GUARD.encode(),
            )
        # With the explicit opt-out it is dropped and listed, and it kills nothing.
        code, out, data = run_gate(
            repo, *FILES, "--test", WEAK, "--also-test", RED_REFERENCING, "--drop-red-also-tests"
        )
        check(
            CID,
            f"also-test: with --drop-red-also-tests a red proof is dropped, listed, and kills "
            f"nothing (got {code})",
            weak_scenario_ok(repo, code, out, data)
            and "DROPPED (baseline FAIL)" in out
            and "1 ALSO-TEST(S) RED ON THE UNMUTATED TREE" in out
            and "--drop-red-also-tests given" in out
            and "BASELINE RED" not in out
            and all(m.get("killed_by") != RED_REFERENCING for m in data.get("mutants", [])),
        )
        code, out, data = run_gate(
            repo, *FILES, "--test", STRONG, "--also-test", RED_REFERENCING, "--drop-red-also-tests"
        )
        check(
            CID,
            f"also-test: the opt-out with a strong own test passes on that test alone (got {code})",
            code == 0
            and {m["status"] for m in data.get("mutants", [])} == {"KILLED"}
            and all(m.get("killed_by") != RED_REFERENCING for m in data.get("mutants", [])),
        )
        code, out, data = run_gate(repo, *FILES, "--test", RED_REFERENCING, "--also-test", STRONG)
        check(
            CID,
            f"also-test: a red --test is still BASELINE RED whatever the also-tests (got {code})",
            code == 1
            and "BASELINE RED" in out
            and all(m["status"] != "KILLED" for m in data.get("mutants", [])),
        )
    finally:
        indirect.unlink()
        red.unlink()
    texts: dict[str, str | None] = {"a": "import pkg.mod", "b": "import pkg.x", "raw": None}
    check(
        CID,
        "also-test: only the commands whose file names the module are chosen",
        mg.also_tests_for("pkg/mod.py", list(texts), texts) == ["a"],
    )
    check(
        CID,
        "also-test: no fallback when nothing names the module",
        mg.also_tests_for("pkg/none.py", list(texts), texts) == [],
    )


ENV_PROBE = f"{PY} tests/test_env_probe.py"
# Passes on a complete run and fails only when the gate marks the run as one against a mutant.
ENV_PROBE_TEST = (
    TEST_PRELUDE
    + """
import os
sys.exit(1 if os.environ.get("MUTATION_GATE_MUTANT") == "1" else 0)
"""
)


MEDIUM = f"{PY} tests/test_medium.py"
# Pins _validate_name and normalize only: with the weak test, each kills mutants the other leaves
# green and some check_access mutants survive both, so the order matters and survivors exist.
MEDIUM_TEST = (
    TEST_PRELUDE
    + """
assert raises(_validate_name, "")
assert raises(_validate_name, 5)
assert not raises(_validate_name, "bob")
assert normalize("trim", " a ") == "a"
assert normalize("fold", "Stra\u00dfe") == "strasse"
"""
)


def _mutant_key(m: dict) -> tuple:
    return (m["file"], m["function"], m["operator"], m["line"], m["summary"])


def _survivor_keys(data: dict) -> set[tuple]:
    return {_mutant_key(m) for m in data.get("mutants", []) if m["status"] == "SURVIVED"}


def replay_ok(
    mutants: list[dict], selection: list[str] | dict[str, list[str]], reorder: bool = True
) -> bool:
    """Every mutant ran exactly the commands the documented order gives: its file's default
    order, with the command that last FAILED on a mutant of the same function of the same file
    first (never a timeout, never another function's). A survivor ran them all; a killed mutant
    stopped at its killer."""
    memory: dict[tuple[str, str], str] = {}
    for m in mutants:
        fn = (m["file"], m["function"])
        chosen = selection[m["file"]] if isinstance(selection, dict) else selection
        order = mg.killer_first(chosen, memory.get(fn) if reorder else None)
        if m["status"] == "SURVIVED":
            expected = len(order)
        elif m["killed_by"] in order:
            expected = order.index(m["killed_by"]) + 1
        else:
            return False
        if m.get("commands_run") != expected:
            return False
        if m["status"] == "KILLED":
            memory[fn] = m["killed_by"]
    return bool(mutants)


def direct_survivors(repo: Path, commands: list[str]) -> dict[str, set[tuple]]:
    """For each command, the mutants it leaves green, found WITHOUT the gate's loop: every
    generated mutant is applied here and every command is run on it, one fresh process each,
    in no remembered order. This is the oracle no fault in the loop can reach."""
    rel = "apps/api/guard.py"
    path = repo / rel
    original = path.read_bytes()
    generated = mg.generate_mutants(rel, original, None, mg.OPERATORS)
    check(CID, "oracle: the fixture's mutants fit under the gate's cap", 0 < len(generated) <= 200)
    green: dict[str, set[tuple]] = {cmd: set() for cmd in commands}
    with tempfile.TemporaryDirectory(prefix="mutation-gate-oracle-") as pyc:
        # The gate's own marker for a run against a mutant, so a proof that stops early under it
        # is judged here as it is there.
        env = dict(
            os.environ,
            PYTHONPYCACHEPREFIX=pyc,
            PYTHONDONTWRITEBYTECODE="1",
            **{mg.MUTANT_ENV: "1"},
        )
        keys = [(m.file, m.function, m.operator, m.line, m.summary) for m in generated]
        check(CID, "oracle: every mutant has its own key", len(set(keys)) == len(keys))
        try:
            for m in generated:
                path.write_bytes(m.apply(original))
                for cmd in commands:
                    done = subprocess.run(
                        cmd, shell=True, cwd=repo, env=env, capture_output=True, timeout=120
                    )
                    if done.returncode == 0:
                        green[cmd].add((m.file, m.function, m.operator, m.line, m.summary))
        finally:
            path.write_bytes(original)
    return green


def moved_killer_left_green(mutants: list[dict], selection: list[str]) -> tuple[int, int]:
    """How many mutants met a remembered killer that was really moved to the front and passed:
    (those another command then killed, those that survived). Both must happen for the path
    'the moved killer passes, the other commands still judge' to have been run at all."""
    memory: dict[tuple[str, str], str] = {}
    killed_by_other = survived = 0
    for m in mutants:
        fn = (m["file"], m["function"])
        killer = memory.get(fn)
        if killer is not None and killer != selection[0] and m["killed_by"] != killer:
            if m["status"] == "SURVIVED":
                survived += 1
            elif m["status"] == "KILLED":
                killed_by_other += 1
        if m["status"] == "KILLED":
            memory[fn] = m["killed_by"]
    return killed_by_other, survived


def order_scenario_ok(
    repo: Path, gate: Path, oracle: set[tuple], also: str = "", moved: bool = False
) -> tuple[bool, str]:
    """What a correct gate must do with the weak test and one unchanged partial proof: exactly
    the mutants both leave green when each is run on every mutant outside the gate (`oracle`),
    and the documented commands. With `moved`, the run must also contain mutants on which a
    killer that was moved to the front passed, some killed afterwards and some surviving."""
    also = also or MEDIUM
    code, _, data = run_gate(repo, *FILES, "--test", WEAK, "--also-test", also, gate=gate)
    mutants = data.get("mutants", [])
    killers = {m["killed_by"] for m in mutants if m["status"] == "KILLED"}
    after, survived = moved_killer_left_green(mutants, [WEAK, also])
    ok = (
        code == 1
        and bool(oracle)
        and _survivor_keys(data) == oracle
        and killers == {WEAK, also}
        and replay_ok(mutants, [WEAK, also])
        and (not moved or (after > 0 and survived > 0))
        and guard_bytes(repo) == GUARD.encode()
    )
    return ok, (
        f"exit {code}, {len(_survivor_keys(data))} survivor(s) against {len(oracle)}, "
        f"commands {sum(m.get('commands_run', 0) for m in mutants)}, a moved killer passed on "
        f"{after} killed and {survived} surviving"
    )


def timeout_scenario_ok(repo: Path, gate: Path) -> tuple[bool, str]:
    """A command that times out is never moved to the front: every mutant still pays the
    passing weak test first, although the slow command 'killed' the mutant before it."""
    digest = hashlib.sha256(GUARD.encode()).hexdigest()
    slow = f"{PY} tests/slow_when_mutated.py {digest}"
    code, _, data = run_gate(
        repo, *FILES, "--test", WEAK, "--also-test", slow, "--timeout", "2", "--operators", "M1,M2",
        gate=gate,
    )  # fmt: skip
    mutants = data.get("mutants", [])
    timed_out = [m for m in mutants if m["status"] == "TIMEOUT"]
    functions = [m["function"] for m in timed_out]
    ok = (
        code == 0
        and any(functions.count(f) >= 2 for f in functions)
        and all(m["killed_by"] == slow and m["commands_run"] == 2 for m in timed_out)
        and replay_ok(mutants, [WEAK, slow])
        and guard_bytes(repo) == GUARD.encode()
    )
    return (
        ok,
        f"exit {code}, {[(m['function'], m['status'], m.get('commands_run')) for m in mutants]}",
    )


def killer_first_ok(module: object) -> bool:
    """`killer_first` only reorders the selection, with the remembered killer in front."""
    try:
        kf = module.killer_first  # type: ignore[attr-defined]
        chosen = ["a", "b", "c", "d"]
        return bool(
            kf(chosen, None) == chosen
            and kf(chosen, "a") == chosen
            and kf(chosen, "c") == ["c", "a", "b", "d"]
            and kf(chosen, "d") == ["d", "a", "b", "c"]
            and kf(chosen, "z") == chosen  # a command that was not selected never judges
            and kf([], "a") == []
            and kf(["a", "a", "b"], "a") == ["a", "a", "b"]  # a repeated command keeps its repeats
            and kf(["a", "b", "a"], "b") == ["b", "a", "a"]
            and kf(chosen, "c") is not chosen
            and chosen == ["a", "b", "c", "d"]  # the selection itself is not changed
        )
    except Exception:  # noqa: BLE001 -- a broken copy may raise instead of answering
        return False


def _load_gate(path: Path, name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # the dataclasses in the gate look their module up by name
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


PARTIAL = f"{PY} tests/test_partial.py"
# Pins one guard of check_access and nothing else.
PARTIAL_TEST = (
    TEST_PRELUDE
    + """
assert raises(check_access, "", "r", {"r"}, True)
"""
)
TWO = f"{PY} tests/test_two.py"
STRONG_TWO = f"{PY} tests/test_strong_two.py"
GUARD2 = """class Bad(Exception):
    pass


def normalize(value):
    if not isinstance(value, str):
        raise Bad("text required")
    return value.strip()
"""
TWO_TEST = """import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "apps" / "api"))
import guard2

def bad(value):
    try:
        guard2.normalize(value)
    except guard2.Bad:
        return True
    return False

assert bad(5)
assert not bad("a")
assert guard2.normalize(" a ") == "a"
assert guard2.normalize("a ") == "a"
assert guard2.normalize(" a") == "a"
"""
_KEY = "(m.file, m.function)"
_MOVE = "    return [killer, *chosen[:at], *chosen[at + 1 :]]\n"


def test_the_last_killer_runs_first_and_no_verdict_changes(repo: Path, base: Path) -> None:
    check(CID, "order: killer_first only reorders the selection", killer_first_ok(mg))
    # The weak test first, then the unchanged strong proof: the strong proof kills what the weak
    # one leaves green. After its first kill in a function it runs first for that function; the
    # next function starts from the default order again.
    code, out, data = run_gate(repo, *FILES, "--test", WEAK, "--also-test", STRONG)
    mutants = data.get("mutants", [])
    strong_first = [m for m in mutants if m["killed_by"] == STRONG and m["commands_run"] == 1]
    strong_second = [m for m in mutants if m["killed_by"] == STRONG and m["commands_run"] == 2]
    functions_strong_kills = {m["function"] for m in mutants if m["killed_by"] == STRONG}
    check(
        CID,
        f"order: every mutant is still KILLED and each ran exactly the commands the documented "
        f"order gives (exit {code}, {len(strong_first)} killed by the strong proof as the first "
        f"command, {len(strong_second)} as the second, in {len(functions_strong_kills)} functions)",
        code == 0
        and {m["status"] for m in mutants} == {"KILLED"}
        and replay_ok(mutants, [WEAK, STRONG])
        and bool(strong_first)
        and len(functions_strong_kills) >= 2
        and len(strong_second) >= len(functions_strong_kills),
    )
    fixed_code, _, fixed = run_gate(
        repo, *FILES, "--test", WEAK, "--also-test", STRONG, "--fixed-order"
    )
    fixed_mutants = fixed.get("mutants", [])
    check(
        CID,
        f"order: --fixed-order never reorders and reports the same verdicts (exit {fixed_code})",
        fixed_code == 0
        and replay_ok(fixed_mutants, [WEAK, STRONG], reorder=False)
        and not replay_ok(fixed_mutants, [WEAK, STRONG])
        and [(_mutant_key(m), m["status"]) for m in fixed_mutants]
        == [(_mutant_key(m), m["status"]) for m in mutants],
    )
    medium = repo / "tests" / "test_medium.py"
    medium.write_text(MEDIUM_TEST, encoding="utf-8")
    try:
        # The oracle: each command run on every mutant outside the gate. A mutant survives two
        # independent tests exactly when each of them leaves it green.
        partial = repo / "tests" / "test_partial.py"
        partial.write_text(PARTIAL_TEST, encoding="utf-8")
        green = direct_survivors(repo, [WEAK, MEDIUM, STRONG, PARTIAL])
        oracle = green[WEAK] & green[MEDIUM]
        partial_oracle = green[WEAK] & green[PARTIAL]
        check(
            CID,
            f"oracle: each partial test leaves mutants green that the other kills, and the "
            f"strong test leaves none ({len(green[WEAK])}, {len(green[MEDIUM])}, "
            f"{len(oracle)} common, {len(green[STRONG])})",
            bool(oracle) and oracle < green[WEAK] and oracle < green[MEDIUM] and not green[STRONG],
        )
        _, _, weak_alone = run_gate(repo, *FILES, "--test", WEAK)
        check(
            CID,
            "order: one command alone leaves exactly the mutants it leaves green outside the gate",
            _survivor_keys(weak_alone) == green[WEAK]
            and all(m["commands_run"] == 1 for m in weak_alone.get("mutants", [])),
        )
        ok, detail = order_scenario_ok(repo, GATE, oracle)
        check(
            CID,
            f"order: the survivors are exactly those of each test alone, and each mutant ran "
            f"the documented commands ({detail})",
            ok,
        )
        # The partial proof kills only what the empty-name guard protects. After its first kill
        # in check_access it runs first there and PASSES on most later mutants: the weak test
        # must still judge each of them, killing some and leaving the others as survivors.
        ok, detail = order_scenario_ok(repo, GATE, partial_oracle, also=PARTIAL, moved=True)
        check(
            CID,
            f"order: where a moved killer passes, the other command still judges the mutant and "
            f"the survivors are those found outside the gate ({detail})",
            ok,
        )
        # A gate that reports a survivor as KILLED by its function's moved killer.
        moved_kill = _broken_gate(
            base / "order9",
            "            finally:\n                restore(path, original)\n",
            '                if m.status == "SURVIVED" and killer not in '
            "(None, per_file[m.file][0]):\n"
            '                    m.status, m.killed_by, m.commands_run = "KILLED", killer, 1\n'
            "            finally:\n                restore(path, original)\n",
        )
        ok, detail = order_scenario_ok(repo, moved_kill, partial_oracle, also=PARTIAL, moved=True)
        check(
            CID,
            f"fault injection: a gate that credits a surviving mutant to the moved killer is "
            f"rejected ({detail})",
            not ok,
        )
        # A gate that stops judging a mutant once its moved killer has passed.
        moved_stop = _broken_gate(
            base / "order10",
            '                    if verdict != "PASS":\n',
            '                    if verdict == "PASS" and cmd == killer != per_file[m.file][0]:\n'
            "                        m.commands_run = len(per_file[m.file])\n"
            "                        break\n"
            '                    if verdict != "PASS":\n',
        )
        ok, detail = order_scenario_ok(repo, moved_stop, partial_oracle, also=PARTIAL, moved=True)
        check(
            CID,
            f"fault injection: a gate that lets a passing moved killer end the mutant's run is "
            f"rejected ({detail})",
            not ok,
        )
        ok, detail = timeout_scenario_ok(repo, GATE)
        check(CID, f"order: a command that timed out is not moved to the front ({detail})", ok)
        # Law 1 on the rule. A gate that runs ONLY the remembered killer reports a mutant the
        # other command kills as a survivor after one command.
        killer_only = _broken_gate(base / "order1", _MOVE, "    return [killer]\n")
        ok, detail = order_scenario_ok(repo, killer_only, oracle)
        check(
            CID,
            f"fault injection: a gate that runs only the remembered killer is rejected ({detail})",
            not ok,
        )
        check(
            CID,
            "fault injection: a killer_first that drops the other commands is rejected",
            not killer_first_ok(_load_gate(killer_only, "mutation_gate_order1")),
        )
        # A gate that stops counting the commands it runs cannot show a survivor ran them all.
        uncounted = _broken_gate(base / "order2", "                    m.commands_run += 1\n", "")
        ok, detail = order_scenario_ok(repo, uncounted, oracle)
        check(
            CID,
            f"fault injection: a gate that does not count its commands is rejected ({detail})",
            not ok,
        )
        # A gate whose memory turns a survivor into a kill (the gate-weakening direction).
        false_kill = _broken_gate(
            base / "order3",
            'm.status = "SURVIVED"\n',
            'm.status = "KILLED" if (m.file, m.function) in function_killer else "SURVIVED"\n',
        )
        ok, detail = order_scenario_ok(repo, false_kill, oracle)
        check(
            CID,
            f"fault injection: a gate whose memory kills a surviving mutant is rejected ({detail})",
            not ok,
        )
        # A gate that remembers the last killer of the FILE: the next function's first mutant
        # would run the unchanged proof first and never the change's own tests.
        per_file_memory = _broken_gate(base / "order4", _KEY, "(m.file, 0)")
        _, _, data4 = run_gate(
            repo, *FILES, "--test", WEAK, "--also-test", STRONG, gate=per_file_memory
        )
        check(
            CID,
            "fault injection: a gate that remembers a killer across functions is rejected",
            bool(data4.get("mutants")) and not replay_ok(data4.get("mutants", []), [WEAK, STRONG]),
        )
        # A gate that remembers a command that only timed out.
        remembers_timeout = _broken_gate(
            base / "order5",
            '                        if verdict == "FAIL":\n',
            "                        if True:\n",
        )
        ok, detail = timeout_scenario_ok(repo, remembers_timeout)
        check(
            CID,
            f"fault injection: a gate that moves a timed-out command to the front is rejected "
            f"({detail})",
            not ok,
        )
        # A gate that ignores --fixed-order.
        ignores_flag = _broken_gate(base / "order6", "None if args.fixed_order else ", "")
        _, _, data6 = run_gate(
            repo, *FILES, "--test", WEAK, "--also-test", STRONG, "--fixed-order", gate=ignores_flag
        )
        check(
            CID,
            "fault injection: a gate that ignores --fixed-order is rejected",
            bool(data6.get("mutants"))
            and not replay_ok(data6.get("mutants", []), [WEAK, STRONG], reorder=False),
        )
        # Two modules that each have a function of the same name. The unchanged proof kills
        # guard.py's mutants and names guard2 too (so it is selected there) but kills none of
        # guard2's: its kill in guard.normalize must not put it first for guard2.normalize.
        two = repo / "apps" / "api" / "guard2.py"
        two.write_text(GUARD2, encoding="utf-8")
        (repo / "tests" / "test_two.py").write_text(TWO_TEST, encoding="utf-8")
        (repo / "tests" / "test_strong_two.py").write_text(
            STRONG_TEST + "\n# guard2 is named here: selected for it, kills nothing in it\n",
            encoding="utf-8",
        )
        _git(repo, "add", "apps/api/guard2.py", "tests/test_two.py", "tests/test_strong_two.py")
        _git(repo, "commit", "-q", "-m", "second module")
        try:
            both = ["--files", "apps/api/guard.py", "apps/api/guard2.py"]
            per_file = {
                "apps/api/guard.py": [TWO, STRONG_TWO],
                "apps/api/guard2.py": [TWO, STRONG_TWO],
            }

            def two_files_ok(gate: Path) -> tuple[bool, str]:
                code, _, data = run_gate(
                    repo, *both, "--test", TWO, "--also-test", STRONG_TWO, gate=gate
                )
                ms = data.get("mutants", [])
                first = [
                    m
                    for m in ms
                    if m["file"] == "apps/api/guard.py"
                    and m["function"] == "normalize"
                    and m["killed_by"] == STRONG_TWO
                ]
                second = [
                    m
                    for m in ms
                    if m["file"] == "apps/api/guard2.py" and m["function"] == "normalize"
                ]
                ok = (
                    code == 0
                    and bool(first)
                    and bool(second)
                    and all(m["killed_by"] == TWO and m["commands_run"] == 1 for m in second)
                    and replay_ok(ms, per_file)
                )
                return ok, f"exit {code}, {len(first)} and {len(second)} mutants of normalize"

            ok, detail = two_files_ok(GATE)
            check(
                CID,
                f"order: a kill in one module's function is not remembered for another module's "
                f"function of the same name ({detail})",
                ok,
            )
            by_name = _broken_gate(base / "order8", _KEY, "(0, m.function)")
            ok, detail = two_files_ok(by_name)
            check(
                CID,
                f"fault injection: a gate that remembers a killer by function name alone is "
                f"rejected ({detail})",
                not ok,
            )
        finally:
            _git(repo, "reset", "-q", "--hard", "HEAD~1")
        # A killer_first that admits a command that was not selected for the module.
        unselected = _broken_gate(
            base / "order7",
            "    if killer is None or killer not in chosen:\n",
            "    if killer is None:\n",
        )
        check(
            CID,
            "fault injection: a killer_first that admits an unselected command is rejected",
            not killer_first_ok(_load_gate(unselected, "mutation_gate_order7")),
        )
    finally:
        medium.unlink()
        (repo / "tests" / "test_partial.py").unlink(missing_ok=True)
        _git(repo, "checkout", "--", "apps/api/guard.py")
    check(CID, "order: the fixture is as it was", guard_bytes(repo) == GUARD.encode())


def test_only_a_run_against_a_mutant_carries_the_mutant_marker(repo: Path) -> None:
    # A slow proof may stop at its first failed check when it runs against a mutant. The marker
    # must be there for every mutant run and for no baseline run, also when the gate itself is
    # started from an environment that already has it.
    probe = repo / "tests" / "test_env_probe.py"
    probe.write_text(ENV_PROBE_TEST, encoding="utf-8")
    outer = os.environ.get(mg.MUTANT_ENV)
    try:
        for inherited in (None, "1"):
            if inherited is None:
                os.environ.pop(mg.MUTANT_ENV, None)
            else:
                os.environ[mg.MUTANT_ENV] = inherited
            code, out, data = run_gate(repo, *FILES, "--test", ENV_PROBE)
            statuses = {m["status"] for m in data.get("mutants", [])}
            check(
                CID,
                f"mutant marker: unset for the baseline, set for every mutant run (inherited="
                f"{inherited!r}, got {code}, {statuses})",
                code == 0 and statuses == {"KILLED"} and "BASELINE RED" not in out,
            )
    finally:
        if outer is None:
            os.environ.pop(mg.MUTANT_ENV, None)
        else:
            os.environ[mg.MUTANT_ENV] = outer
        probe.unlink()


def _broken_gate(base: Path, old: str, new: str) -> Path:
    """A copy of the real gate with one fault injected (Law 1 on the gate)."""
    scripts = base / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "__init__.py").write_text("")
    shutil.copy(ROOT / "scripts" / "product_truth_check.py", scripts / "product_truth_check.py")
    src = GATE.read_text(encoding="utf-8")
    check(CID, f"fault-injection target present in the gate: {old!r}", old in src)
    (scripts / "mutation_gate.py").write_text(src.replace(old, new), encoding="utf-8")
    return scripts / "mutation_gate.py"


def test_fault_injection_this_test_rejects_a_broken_gate(repo: Path, base: Path) -> None:
    always_killed = _broken_gate(base / "fi1", 'm.status = "SURVIVED"\n', 'm.status = "KILLED"\n')
    code, out, data = run_gate(repo, *FILES, "--test", WEAK, gate=always_killed)
    check(
        CID,
        "fault injection: an always-KILLED gate is rejected by the weak-scenario predicate",
        not weak_scenario_ok(repo, code, out, data),
    )
    no_restore = _broken_gate(
        base / "fi2", "                restore(path, original)\n", "                pass\n"
    )
    code, out, data = run_gate(repo, *FILES, "--test", WEAK, gate=no_restore)
    check(
        CID,
        "fault injection: a gate that skips restore is rejected by the predicate",
        not weak_scenario_ok(repo, code, out, data),
    )
    _git(repo, "checkout", "--", "apps/api/guard.py")
    check(CID, "fixture repaired after fault injection", guard_bytes(repo) == GUARD.encode())
    # A gate that credits a mutant to a test which does not reference its module.
    indirect = _write_indirect_strong(repo)
    try:
        any_test = _broken_gate(
            base / "fi3",
            'if texts.get(cmd) is None or references_module(texts[cmd] or "", rel)',
            "if True",
        )
        code, out, data = run_gate(
            repo, *FILES, "--test", INDIRECT_STRONG, "--test", WEAK, gate=any_test
        )
        check(
            CID,
            "fault injection: a gate that ignores references is caught (it reports no survivor)",
            code == 0 and not [m for m in data.get("mutants", []) if m["status"] == "SURVIVED"],
        )
    finally:
        indirect.unlink()
    # A gate that lets an also-test red on the unmutated tree judge mutants: it "kills" them all.
    red = repo / "tests" / "test_red_referencing.py"
    red.write_text("from guard import normalize\nraise SystemExit(1)\n", encoding="utf-8")
    try:
        keeps_red = _broken_gate(
            base / "fi4",
            'if verdict != "PASS":\n                # Not this change',
            "if False:\n                # Not this change",
        )
        code, out, data = run_gate(
            repo,
            *FILES,
            "--test",
            WEAK,
            "--also-test",
            RED_REFERENCING,
            "--drop-red-also-tests",
            gate=keeps_red,
        )
        check(
            CID,
            "fault injection: a gate that keeps a red also-test is rejected by the predicate",
            not weak_scenario_ok(repo, code, out, data),
        )
        # A gate that does not fail on a red referencing also-test (the silent drop).
        silent = _broken_gate(
            base / "fi5",
            "            if not args.drop_red_also_tests:\n",
            "            if False:\n",
        )
        code, out, data = run_gate(
            repo, *FILES, "--test", STRONG, "--also-test", RED_REFERENCING, gate=silent
        )
        check(
            CID,
            "fault injection: a gate that silently drops a red also-test is caught (it exits 0)",
            code == 0,
        )
    finally:
        red.unlink()
    # A gate that never marks a mutant run, and one that marks the baseline too.
    probe = repo / "tests" / "test_env_probe.py"
    probe.write_text(ENV_PROBE_TEST, encoding="utf-8")
    try:
        unmarked = _broken_gate(
            base / "fi6",
            "run_command(cmd, root, mutant_env, args.timeout)",
            "run_command(cmd, root, env, args.timeout)",
        )
        code, out, data = run_gate(repo, *FILES, "--test", ENV_PROBE, gate=unmarked)
        check(
            CID,
            "fault injection: a gate that does not mark mutant runs is caught (survivors remain)",
            code == 1 and bool([m for m in data.get("mutants", []) if m["status"] == "SURVIVED"]),
        )
        marks_baseline = _broken_gate(
            base / "fi7",
            "        env.pop(MUTANT_ENV, None)  # a baseline is always a complete run\n",
            '        env[MUTANT_ENV] = "1"\n',
        )
        code, out, data = run_gate(repo, *FILES, "--test", ENV_PROBE, gate=marks_baseline)
        check(
            CID,
            "fault injection: a gate that marks the baseline run is caught (baseline red)",
            code == 1 and "BASELINE RED" in out,
        )
    finally:
        probe.unlink()


def _m9(source: str) -> list[str]:
    mutants = mg.generate_mutants("apps/api/m9.py", source.encode(), None, ("M9",))
    return sorted(m.summary for m in mutants)


def test_no_normalization_mutant_on_an_already_normalized_module_constant() -> None:
    # `C.strip().lower()` is `C` when C is a module constant bound once to a normalized string
    # literal: the mutant on that operand is equivalent by construction, so it is not generated
    # (2026-12-02: two workers asked for allowlist entries for exactly this). Every other
    # operand, and every name the rule cannot prove, still gets its mutant.
    both = ["C -> C.strip().lower()", "p -> p.strip().lower()"]
    cases: list[tuple[str, str, list[str]]] = [
        (
            "normalized constant: only the other side is mutated",
            'C = ".gitattributes"\n\n\ndef f(p):\n    return p == C\n',
            ["p -> p.strip().lower()"],
        ),
        (
            "annotated normalized constant",
            'C: str = "blob"\n\n\ndef f(p):\n    return C != p\n',
            ["p -> p.strip().lower()"],
        ),
        ("upper-case value", 'C = "Abc"\n\n\ndef f(p):\n    return p == C\n', both),
        ("padded value", 'C = " abc"\n\n\ndef f(p):\n    return p == C\n', both),
        (
            "assigned twice at module level",
            'C = "a"\nC = "b"\n\n\ndef f(p):\n    return p == C\n',
            both,
        ),
        (
            "rebound through global",
            'C = "a"\n\n\ndef g():\n    global C\n    C = "B"\n\n\n'
            "def f(p):\n    return p == C\n",
            both,
        ),
        (
            "shadowed by a parameter",
            'C = "a"\n\n\ndef f(p, C):\n    return p == C\n',
            both,
        ),
        (
            "shadowed by a loop target elsewhere",
            'C = "a"\n\n\ndef g(xs):\n    for C in xs:\n        pass\n\n\n'
            "def f(p):\n    return p == C\n",
            both,
        ),
        (
            "function-local constant",
            'def f(p):\n    C = "a"\n    return p == C\n',
            both,
        ),
        (
            "imported constant",
            "from x import C\n\n\ndef f(p):\n    return p == C\n",
            both,
        ),
        (
            "not a string literal",
            'C = "a" + "b"\n\n\ndef f(p):\n    return p == C\n',
            both,
        ),
        (
            "attribute operand",
            'C = "a"\n\n\ndef f(p, o):\n    return p == o.C\n',
            ["o.C -> o.C.strip().lower()", "p -> p.strip().lower()"],
        ),
        (
            "membership probe that is a normalized constant",
            'C = "a"\n\n\ndef f(s):\n    return C in s\n',
            [],
        ),
    ]
    for label, source, expected in cases:
        got = _m9(source)
        check(CID, f"M9 on a module constant: {label} (got {got})", got == expected)
    tree = mg.ast.parse('A = "a"\nB = "B"\nC = "c"\nC = "d"\nD = 1\n')
    check(
        CID,
        "normalized_constants names only single-bound, normalized string constants",
        mg.normalized_constants(tree) == frozenset({"A"}),
    )


def test_mutation_roots_cover_every_production_python_tree() -> None:
    # FTF-0902 round 4 passed vacuously ("targets=[]") because packages/security was outside the
    # roots the gate mutates. Every package and the gate/sync scripts must be in scope; the gate
    # itself and tests never are.
    for rel in (
        "packages/security/network_policy_templates.py",
        "packages/litellm_client/connection_validation.py",
        "packages/storage/tenant_policy.py",
        "scripts/task_claim.py",
        "apps/api/app/main.py",
        "workers/data/record_schema_validator.py",
        "infra/internal/mlflow/gate/sovra_mlflow_gate.py",
        "infra/internal/factory/migrate.py",
    ):
        check(CID, f"{rel} is in mutation scope", mg.under_source_roots(rel))
    # 2026-12-03: the MLflow gate shipped outside the roots and was never mutated in CI. Every
    # tracked Python file is a test, inside the roots, the gate itself, a package marker directly
    # under a top-level directory, or under a prefix named as not product code.
    tracked = _git(ROOT, "ls-files", "*.py").split()
    stray = [
        f
        for f in tracked
        if not mg.is_test_path(f)
        and not mg.under_source_roots(f)
        and f != "scripts/mutation_gate.py"
        and not f.startswith(mg.NOT_PRODUCT_PREFIXES)
        and not (f.count("/") == 1 and f.endswith("/__init__.py"))
    ]
    check(CID, f"no production Python outside the mutation roots (found {stray})", not stray)
    check(
        CID,
        "the not-product prefixes are exactly tooling, editor skills and documentation",
        mg.NOT_PRODUCT_PREFIXES == ("tools/", ".claude/", "docs/"),
    )
    check(
        CID, "the gate never mutates itself", not mg.under_source_roots("scripts/mutation_gate.py")
    )
    check(CID, "files outside every root stay out of scope", not mg.under_source_roots("docs/x.py"))


def main() -> None:
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mutation-gate-test-") as tmp:
        base = Path(tmp)
        repo = make_repo(base)
        test_mutation_roots_cover_every_production_python_tree()
        test_no_normalization_mutant_on_an_already_normalized_module_constant()
        test_every_operator_generates_a_localized_parseable_mutant()
        test_weak_test_reports_survivors_and_fails(repo)
        test_strong_test_kills_every_mutant(repo)
        test_diff_mode_targets_only_changed_functions(repo)
        test_allowlist_suppresses_exactly_its_entries(repo)
        test_refusals_and_usage_errors(repo)
        test_timeout_counts_as_killed_and_restores(repo)
        test_interrupt_restores_tree(repo)
        test_a_mutant_runs_against_the_tests_that_reference_its_module(repo)
        test_an_unchanged_proof_judges_only_the_modules_it_references(repo)
        test_only_a_run_against_a_mutant_carries_the_mutant_marker(repo)
        test_the_last_killer_runs_first_and_no_verdict_changes(repo, base)
        test_fault_injection_this_test_rejects_a_broken_gate(repo, base)

    if FAILURES:
        print(f"mutation gate: {len(FAILURES)} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"mutation gate: all checks passed ({time.monotonic() - t0:.1f}s)")
    sys.exit(0)


if __name__ == "__main__":
    main()
