#!/usr/bin/env python3
"""
FTF-1803 -- Security architecture.

`docs/operations/security_architecture.md` maps trust boundaries, threats, controls and residual
risks to the code on main. This test is its Definition of Done: the document must stay true to
the code (CLAUDE.md Law 7, designed is not wired).

Checks on the machine-readable `security-controls` block:
  1. Every `path::symbol` implementation exists and the symbol is a top-level def, class or
     assignment in that file (parsed with ast, never grep).
  2. Every cited test file exists.
  3. Status is never above the tracker: `certified` needs every task CERTIFIED in
     docs/spec-matrix.yaml or a `**<id>: CERTIFIED (L2)**` line in docs/certifications/ledger.md;
     `provisional` needs every task at least PROVISIONAL (or certified); `merged-unreviewed` needs
     merged code; `not-built` controls cite no implementation. Every task id exists in the matrix
     (a child slice's parent must).
  4. Wiring is real: a `live` or `operator-cli` control names entry points (API app factory, a
     `*_routes.py` module, or a module with a `__main__` guard) that sit on a real use chain of
     the first implementation symbol -- a reverse call graph at top-level-definition granularity
     (each hop imports the next file and references the name, never an import alone); a
     `library-only` control's first symbol is on no entry point's use chain. `ci-gate` controls'
     tests are run by ci.yml, and the section 4 table agrees with the block.
  5. Every control area the packet requires (section 51 security tests plus the architecture
     scope) is addressed by at least one control.
  6. Threats and risks: every threat and risk id in the block has a row in the page, every
     threat row names controls that exist, and every control id in a row exists.
  7. Negative acceptance: the page states that a private-cloud label or canary result is not a
     blanket no-leak guarantee, and no line makes an absolute no-leak claim.
  8. Fault injection: each check is shown able to fail on a mutated copy of the page.

Run directly: python3 tests/documentation/test_ftf_1803.py
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
DOC = ROOT / "docs/operations/security_architecture.md"
MATRIX = ROOT / "docs/spec-matrix.yaml"
LEDGER = ROOT / "docs/certifications/ledger.md"
CI_TEXT = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
IMPORT_ROOTS = (ROOT, ROOT / "apps/api")
ENTRY_SCAN_DIRS = ("apps", "workers")
MAX_IMPORT_DEPTH = 16

STATUSES = {"certified", "provisional", "merged-unreviewed", "not-built"}
WIRINGS = {"live", "operator-cli", "ci-gate", "library-only", "none"}
REQUIRED_AREAS = {
    # Section 51 "Security tests"
    "rbac",
    "tenant_isolation_rls",
    "idor",
    "csrf",
    "injection",
    "secret_leakage",
    "prompt_telemetry_leakage",
    "zero_egress_canary",
    "dependency_scan",
    "container_scan",
    "sbom",
    # Architecture scope of this task (control plane brief and packet sections 64/71/77/81)
    "secret_handling",
    "network_egress_policy",
    "zero_egress_qualification",
    "device_leases",
    "provisioning_policies",
    "review_export_integrity",
    "private_data_path",
}
NEGATIVE_ACCEPTANCE = (
    "A private-cloud label, a `zero_egress` profile, or a passing canary result is not a blanket\n"
    "  no-leak guarantee."
)
ABSOLUTE_CLAIM = re.compile(
    r"guarantee|leak-free|no leakage|cannot leak|never leaks|zero leakage|proves no leak", re.I
)
NEGATION_BEFORE = re.compile(
    r"\b(not|never|no)\b[^.]*?(guarantee|leak-free|leakage|cannot leak|never leaks|proves no leak)",
    re.I,
)

_failures: list[str] = []


def check(tag: str, condition: object, detail: str = "") -> None:
    if not condition:
        _failures.append(f"{tag}: {detail}")


# -- parsing ----------------------------------------------------------------------------------


def control_block(text: str) -> dict[str, Any]:
    match = re.search(r"```yaml security-controls\n(.*?)\n```", text, re.S)
    if match is None:
        raise ValueError("security-controls block missing")
    data = yaml.safe_load(match.group(1))
    if not isinstance(data, dict) or not isinstance(data.get("controls"), list):
        raise ValueError("security-controls block malformed")
    return data


def top_level_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def tracker_states() -> tuple[dict[str, str], set[str]]:
    matrix = yaml.safe_load(MATRIX.read_text(encoding="utf-8"))
    states = {
        k: v["certification_state"]
        for k, v in matrix.items()
        if isinstance(v, dict) and "certification_state" in v
    }
    ledger = LEDGER.read_text(encoding="utf-8")
    certified_children = set(re.findall(r"\*\*(FTF-[A-Za-z0-9-]+): CERTIFIED \(L2\)\*\*", ledger))
    return states, certified_children


# -- import graph -----------------------------------------------------------------------------


def _resolve_module(dotted: str) -> Path | None:
    parts = dotted.split(".")
    for root in IMPORT_ROOTS:
        base = root.joinpath(*parts)
        if base.with_suffix(".py").is_file():
            return base.with_suffix(".py")
        if (base / "__init__.py").is_file():
            return base / "__init__.py"
    return None


def imported_files(path: Path) -> set[Path]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    found: set[Path] = set()
    for node in ast.walk(tree):
        candidates: list[str] = []
        if isinstance(node, ast.Import):
            candidates = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            candidates = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "import_module":
            if node.args and isinstance(node.args[0], ast.Constant):
                candidates = [str(node.args[0].value)]
        for dotted in candidates:
            resolved = _resolve_module(dotted)
            if resolved is not None:
                found.add(resolved.resolve())
    return found


_IMPORT_CACHE: dict[Path, set[Path]] = {}
_SOURCES: list[tuple[Path, str]] | None = None
_TREES: dict[Path, ast.Module] = {}


def source_files() -> list[tuple[Path, str]]:
    global _SOURCES
    if _SOURCES is None:
        _SOURCES = []
        for d in ("apps", "workers", "packages"):
            for p in sorted((ROOT / d).rglob("*.py")):
                rel = p.relative_to(ROOT).as_posix()
                if "/tests/" in f"/{rel}" or "/alembic/" in rel or "node_modules" in rel:
                    continue
                _SOURCES.append((p.resolve(), p.read_text(encoding="utf-8", errors="replace")))
    return _SOURCES


def _tree(path: Path, text: str) -> ast.Module | None:
    if path not in _TREES:
        try:
            _TREES[path] = ast.parse(text)
        except SyntaxError:
            return None
    return _TREES[path]


def _subtree_uses(node: ast.AST, symbol: str) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == symbol:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr == symbol:
            return True
    return False


_USERS_CACHE: dict[tuple[Path, str], set[Path]] = {}


def files_using(impl: Path, symbol: str) -> set[Path]:
    """Every file on a real use chain of `symbol`: it imports the defining file and uses the
    symbol (a call or reference, never an import alone), or does the same for a top-level
    definition that is itself on the chain. A reverse call graph at top-level-definition
    granularity, so importing a module for some unrelated name does not count."""
    key = (impl.resolve(), symbol)
    if key in _USERS_CACHE:
        return _USERS_CACHE[key]
    users: set[Path] = set()
    seen_targets = {key}
    frontier = [key]
    for _ in range(MAX_IMPORT_DEPTH):
        nxt: list[tuple[Path, str]] = []
        for target_file, sym in frontier:
            for path, text in source_files():
                if sym not in text:
                    continue
                same_file = path == target_file
                if not same_file:
                    if path not in _IMPORT_CACHE:
                        _IMPORT_CACHE[path] = imported_files(path)
                    if target_file not in _IMPORT_CACHE[path]:
                        continue
                tree = _tree(path, text)
                if tree is None or not _subtree_uses(tree, sym):
                    continue
                if not same_file:
                    users.add(path)
                for node in tree.body:
                    name = getattr(node, "name", None)
                    if (
                        name
                        and name != sym
                        and _subtree_uses(node, sym)
                        and (path, name) not in seen_targets
                    ):
                        seen_targets.add((path, name))
                        nxt.append((path, name))
        frontier = nxt
        if not frontier:
            break
    _USERS_CACHE[key] = users
    return users


def reaches_use(entry: Path, impl: Path, symbol: str) -> bool:
    """The entry is on a real use chain of the symbol."""
    return entry.resolve() in files_using(impl, symbol)


def is_entry_point(path: Path) -> bool:
    if path.name == "main.py" and path.parent.name == "app":
        return True
    if path.name.endswith("_routes.py") or path.name == "__main__.py":
        return True
    return '__name__ == "__main__"' in path.read_text(encoding="utf-8", errors="replace")


def all_entry_points() -> list[Path]:
    out: list[Path] = []
    for d in ENTRY_SCAN_DIRS:
        for p in sorted((ROOT / d).rglob("*.py")):
            rel = p.relative_to(ROOT).as_posix()
            if "/tests/" in f"/{rel}" or "/alembic/" in rel or "node_modules" in rel:
                continue
            if is_entry_point(p):
                out.append(p)
    return out


# -- the document checks ----------------------------------------------------------------------


def check_document(text: str) -> list[str]:
    """Every drift finding for `text`; empty when the page is true to the code."""
    _failures.clear()
    try:
        data = control_block(text)
    except (ValueError, yaml.YAMLError) as exc:
        return [f"block: {exc}"]
    states, certified_children = tracker_states()
    controls = data["controls"]
    ids = [c.get("id") for c in controls]
    check("ids-unique", len(ids) == len(set(ids)), "duplicate control id")
    covered: set[str] = set()
    entries_cache: list[Path] | None = None

    for c in controls:
        cid = c.get("id", "?")
        status, wiring = c.get("status"), c.get("wiring")
        check(f"{cid}-status", status in STATUSES, f"unknown status {status!r}")
        check(f"{cid}-wiring", wiring in WIRINGS, f"unknown wiring {wiring!r}")
        check(f"{cid}-limits", str(c.get("limits", "")).strip(), "limits must be stated")
        areas = c.get("areas") or []
        check(f"{cid}-areas", areas and set(areas) <= REQUIRED_AREAS, f"bad areas {areas}")
        covered |= set(areas)
        tasks = c.get("tasks") or []
        check(f"{cid}-tasks", tasks, "no task named")
        impls = c.get("implementation") or []
        tests = c.get("tests") or []

        # 1 + 2: paths and symbols exist
        impl_files: list[Path] = []
        for item in impls:
            path_s, _, symbol = str(item).partition("::")
            path = ROOT / path_s
            if not path.is_file():
                check(f"{cid}-impl-path", False, f"{path_s} does not exist")
                continue
            impl_files.append(path)
            check(
                f"{cid}-impl-symbol",
                symbol and symbol in top_level_names(path),
                f"{symbol!r} is not defined at top level in {path_s}",
            )
        for t in tests:
            check(f"{cid}-test-path", (ROOT / t).is_file(), f"{t} does not exist")
        first_path, _, first_symbol = str(impls[0]).partition("::") if impls else ("", "", "")
        if impl_files and impl_files[0] != ROOT / first_path:
            impl_files = []  # first implementation missing: already reported, skip wiring

        # the section 4 summary row must agree with the block
        row = re.search(rf"^\| {re.escape(cid)} [^|]*\| ([^|]+) \| ([^|]+) \|", text, re.M)
        check(f"{cid}-summary-row", row, "no row in the section 4 table")
        if row:
            check(f"{cid}-summary-status", row.group(1).strip() == status, "table status differs")
            check(
                f"{cid}-summary-wiring",
                str(row.group(2)).strip().split(" ")[0] == wiring,
                "table wiring differs",
            )
        if status in {"certified", "provisional", "merged-unreviewed"}:
            check(f"{cid}-built-wiring", wiring != "none", "built control with wiring none")
        if wiring == "ci-gate":
            for t in tests:
                check(f"{cid}-ci-gate", t in CI_TEXT, f"{t} is not run by ci.yml")
        if status in {"certified", "provisional", "merged-unreviewed"}:
            check(f"{cid}-evidence", impls and tests, "built control needs code and tests")

        # 3: status never above the tracker
        for task in tasks:
            parent = re.sub(r"-(P\d+[a-z]?|F\d+|S\d+|W\d+)$", "", task)
            check(f"{cid}-task-known", task in states or parent in states, f"{task} unknown")
            state = states.get(task, "NONE")
            is_cert = state == "CERTIFIED" or task in certified_children
            if status == "certified":
                check(f"{cid}-certified", is_cert, f"{task} is {state}, not certified")
            elif status == "provisional":
                check(
                    f"{cid}-provisional",
                    is_cert or state == "PROVISIONAL",
                    f"{task} is {state}, not provisional",
                )
        if status == "not-built":
            check(f"{cid}-not-built", not impls and wiring == "none", "not-built cites code")

        # 4: wiring
        entries = [ROOT / e for e in (c.get("entry") or [])]
        if wiring in {"live", "operator-cli"}:
            check(f"{cid}-entry", entries and impl_files, "live control needs entry and code")
            for e in entries:
                if not e.is_file():
                    check(f"{cid}-entry-path", False, f"{e} does not exist")
                    continue
                check(f"{cid}-entry-kind", is_entry_point(e), f"{e.name} is not an entry point")
                if impl_files:
                    check(
                        f"{cid}-entry-reaches",
                        reaches_use(e, impl_files[0], first_symbol),
                        f"{e.relative_to(ROOT)} never reaches a use of {first_symbol}",
                    )
            if wiring == "live":
                check(
                    f"{cid}-live-entry",
                    all(e.name == "main.py" or e.name.endswith("_routes.py") for e in entries),
                    "live wiring needs an API route module or the app factory",
                )
        if wiring == "library-only" and impl_files:
            if entries_cache is None:
                entries_cache = all_entry_points()
            reached_by = [e for e in entries_cache if reaches_use(e, impl_files[0], first_symbol)]
            check(
                f"{cid}-library-only",
                not reached_by,
                f"{first_symbol} is used on a path from "
                + ", ".join(str(e.relative_to(ROOT)) for e in reached_by[:3]),
            )

    # 5: coverage
    check("coverage", REQUIRED_AREAS <= covered, f"unaddressed: {sorted(REQUIRED_AREAS - covered)}")

    # 6: threats and risks have rows; referenced controls exist
    id_set = set(ids)
    for tid in data.get("threats") or []:
        row = re.search(rf"^\| {tid} \|(.*)$", text, re.M)
        check(f"{tid}-row", row, "threat has no row")
        if row:
            refs = re.findall(r"C-[A-Z]+-\d+", row.group(1))
            check(f"{tid}-controls", refs, "threat names no control")
            for r in refs:
                check(f"{tid}-ref", r in id_set, f"{r} is not a control")
    for rid in data.get("risks") or []:
        row = re.search(rf"^\| {rid} \|(.*)$", text, re.M)
        check(f"{rid}-row", row, "risk has no row")
        if row:
            cells = [x.strip() for x in row.group(1).split("|")]
            check(f"{rid}-basis", "tested" in cells or "by-construction" in cells, "no basis")
            for r in re.findall(r"C-[A-Z]+-\d+", row.group(1)):
                check(f"{rid}-ref", r in id_set, f"{r} is not a control")
    for r in set(re.findall(r"\bC-[A-Z]+-\d+\b", text)):
        check("doc-ref", r in id_set, f"{r} is cited but not in the control map")

    # 7: negative acceptance
    check("neg-statement", NEGATIVE_ACCEPTANCE in text, "negative-acceptance statement missing")
    for line in text.splitlines():
        if ABSOLUTE_CLAIM.search(line) and not NEGATION_BEFORE.search(line):
            check("absolute-claim", False, line.strip()[:120])
    return list(_failures)


# -- fault injection --------------------------------------------------------------------------


def _mutate(text: str, old: str, new: str) -> str:
    assert text.count(old) >= 1, f"fault anchor missing: {old!r}"
    return text.replace(old, new, 1)


FAULTS: list[tuple[str, Callable[[str], str], str]] = [
    (
        "live entry imports the module but never uses the symbol",
        lambda t: _mutate(
            t,
            "    entry: [apps/api/app/litellm/connection_routes.py]",
            "    entry: [apps/api/app/datasets/dataset_source_connection_routes.py]",
        ),
        "C-SEC-01-entry-reaches",
    ),
    (
        "summary table disagrees with the block",
        lambda t: _mutate(
            t,
            "| C-CSRF-01 CSRF origin and token check | certified | library-only |",
            "| C-CSRF-01 CSRF origin and token check | certified | live |",
        ),
        "C-CSRF-01-summary-wiring",
    ),
    (
        "ci-gate control whose test CI never runs",
        lambda t: _mutate(
            t,
            "      - tests/tasks/test_ftf_1506.py",
            "      - tests/tasks/test_ftf_0104.py\n      - tests/security/csrf_suite.py",
        ),
        "C-SCAN-02-ci-gate",
    ),
    (
        "absolute claim hidden behind a later negation",
        lambda t: _mutate(
            t,
            "## 6. What this document",
            "Isolation is guaranteed, not a guess.\n\n## 6. What this document",
        ),
        "absolute-claim",
    ),
    (
        "renamed symbol",
        lambda t: _mutate(t, "::execute_tenant_scoped\n", "::execute_tenant_scoped_v2\n"),
        "C-TEN-01-impl-symbol",
    ),
    (
        "missing file",
        lambda t: _mutate(
            t, "packages/storage/tenant_policy.py::validate", "packages/storage/nope.py::validate"
        ),
        "C-TEN-03-impl-path",
    ),
    (
        "missing test",
        lambda t: _mutate(t, "tests/tasks/test_ftf_1503.py", "tests/tasks/test_ftf_1503_gone.py"),
        "C-CSRF-01-test-path",
    ),
    (
        "unreviewed control claimed certified",
        lambda t: _mutate(
            t,
            "    status: merged-unreviewed\n    tasks: [FTF-0805]",
            "    status: certified\n    tasks: [FTF-0805]",
        ),
        "C-PROV-01-certified",
    ),
    (
        "provisional control claimed certified",
        lambda t: _mutate(
            t,
            "    status: provisional\n    tasks: [FTF-0909]",
            "    status: certified\n    tasks: [FTF-0909]",
        ),
        "C-EGR-02-certified",
    ),
    (
        "unwired CSRF claimed live",
        lambda t: _mutate(
            t,
            "    wiring: library-only\n    proof: The dependency",
            "    wiring: live\n    entry: [apps/api/app/projects/project_routes.py]\n"
            "    proof: The dependency",
        ),
        "C-CSRF-01-entry-reaches",
    ),
    (
        "wired control claimed library-only",
        lambda t: _mutate(
            t,
            "    wiring: live\n    entry: [apps/api/app/litellm/model_catalog_routes.py]",
            "    wiring: library-only",
        ),
        "C-MOD-01-library-only",
    ),
    (
        "required area dropped",
        lambda t: _mutate(t, "    areas: [device_leases]", "    areas: [rbac]"),
        "coverage",
    ),
    (
        "threat cites unknown control",
        lambda t: _mutate(t, "| TB6, TB10 | C-NET-01, C-PROV-01 |", "| TB6, TB10 | C-NET-09 |"),
        "T08-ref",
    ),
    (
        "negative acceptance removed",
        lambda t: _mutate(t, "is not a blanket\n  no-leak guarantee.", "is a blanket guarantee."),
        "neg-statement",
    ),
    (
        "absolute claim added",
        lambda t: _mutate(
            t,
            "## 6. What this document",
            "The zero-egress profile ensures zero leakage.\n\n## 6. What this document",
        ),
        "absolute-claim",
    ),
    (
        "not-built control cites code",
        lambda t: _mutate(
            t,
            "    status: not-built\n    tasks: [FTF-1507, FTF-1508, FTF-1509]\n    wiring: none",
            "    status: not-built\n    tasks: [FTF-1507, FTF-1508, FTF-1509]\n    wiring: none\n"
            "    implementation: [tests/security/dependency_scanning.py::parse_uv_lock]",
        ),
        "C-SCAN-03-not-built",
    ),
]


def main() -> int:
    text = DOC.read_text(encoding="utf-8")
    findings = check_document(text)
    for f in findings:
        print(f"FAIL {f}")
    if findings:
        print(f"FTF-1803 security architecture: {len(findings)} drift finding(s)")
        return 1
    controls = control_block(text)["controls"]
    print(f"ok   document true to code: {len(controls)} controls, {len(REQUIRED_AREAS)} areas")

    missed = 0
    for name, mutate, expected in FAULTS:
        got = check_document(mutate(text))
        hit = any(g.startswith(f"{expected}:") for g in got)
        print(
            f"{'ok  ' if hit else 'FAIL'} fault '{name}' -> RED ({expected})"
            if hit
            else f"FAIL fault '{name}' not detected; got {got[:3]}"
        )
        missed += 0 if hit else 1
    if check_document(text):
        print("FAIL clean page no longer passes after fault runs")
        return 1
    if missed:
        print(f"FTF-1803 security architecture: {missed} fault(s) not detected")
        return 1
    print(f"FTF-1803 security architecture tests: all checks passed ({len(FAULTS)} faults RED)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
