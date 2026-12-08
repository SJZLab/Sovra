#!/usr/bin/env python3
"""mutation_gate.py -- machine-enforced fault-injection (mutation) gate.

Law 1 ("nothing proven until test shown able to fail") made mechanical: for
every production function a change touches, this gate breaks the protection
one small, independent way at a time (a "mutant"), re-runs the submitted
tests, and reports every mutant the tests did NOT notice. A surviving mutant
is a protection the tests claim to prove but would stay green without -- the
exact defect the L2 verifier otherwise finds one review round at a time.

Usage:
  python3 scripts/mutation_gate.py --base origin/main \\
      --test "uv run python3 tests/tasks/test_ftf_0307.py" [--test ...] \\
      [--files path ...] [--timeout 300] [--max-mutants 200] \\
      [--allowlist docs/certifications/mutation-allowlist.yaml] [--json out.json]

Target selection:
  * default: production .py files changed in `--base...HEAD`, restricted to
    product_truth_check.SOURCE_ROOTS and never a test file; only
    functions/methods whose line range overlaps a changed hunk
    (`git diff -U0`) are mutated (a pure deletion marks the lines around it,
    so deleting a guard still targets its function).
  * `--files`: mutate every function in exactly those files (whole-file mode,
    used to audit already-merged code); each must sit under SOURCE_ROOTS.

Operators (each mutant is ONE independent AST edit; the edited node is
re-rendered with `ast.unparse` and spliced into the original bytes, so the
rest of the file -- comments, formatting, and any exact-text targets a test's
own fault injection uses -- stays byte-identical):
  M1 guard removal        `raise ...` -> `pass`
  M2 guard bypass         `if <cond>:` whose body raises/returns -> `if False:`
  M3 additive early-return insert `return <literal/Name returned elsewhere,
                          else None>` as the first statement (fail-open)
  M4 comparison flip      == <-> !=, < <-> <=, > <-> >=, is <-> is not,
                          in <-> not in
  M5 boolean op           and <-> or; `not x` -> `x`
  M6 call drop            expression-statement call to validate*/check*/
                          require*/verify*/assert*/ensure*/guard* -> `pass`
  M7 constant hardcode    a value in a returned dict / keyword call ->
                          same-type constant (str->"x", int->0, float->0.0,
                          bool->not); one mutant per key
  M8 field drop           remove one key from a returned dict literal / one
                          keyword from a returned constructor call
  M9 normalization bypass `a == b` -> `a.strip().lower() == b`, and
                          `a in S` -> `a.strip().lower() in S` (Name/Attribute
                          operand), modelling a case/whitespace-tolerant match;
                          not generated for a module constant bound once to an
                          already-normalized string literal (equivalent by
                          construction, see normalized_constants)
  M10 normalizer swap     `.strip()` -> `.lstrip()` / `.rstrip()`, `.lstrip()` /
                          `.rstrip()` -> `.strip()`, `.casefold()` -> `.lower()`;
                          also bare `str.strip` / `str.casefold` references

Lambdas in module- or class-level tables (e.g. a dict of normalizers) are their
own scope, `<lambda@LINE>`, so operators reach their bodies too.

Verdicts: KILLED (some --test exited non-zero), TIMEOUT (a --test exceeded
--timeout; counts as killed, reported separately), SURVIVED (every --test
exited 0). A SURVIVED mutant matching a reviewed allowlist entry
(file, function, operator[, line]) is reported but does not fail the gate.

Test selection per mutant: a mutant is run against the --test commands whose test file
references the mutated module (its dotted path, its repository path, or `from <package> import
<module>`), fastest baseline first; a command naming no test file always runs. When no command
references the module, every command runs. A test that never references a module is not
evidence for it, so narrowing can only turn a KILLED into a SURVIVED, never the reverse: the
gate gets stricter, and a pull request that touches many modules no longer runs every suite
against every mutant (2026-12-02: 758 mutants x 16 suites could not finish in the job's 90
minutes). `--all-tests-per-mutant` restores the old behaviour.

`--also-test` names an unchanged proof (CI passes every tests/tasks and tests/reference file the
pull request did not change but which references a changed module). It judges only the mutants
of the modules its file references, with no fallback; in the default order it runs after the
--test commands. One that references no mutated module is dropped. One that references a mutated
module and is not green on the unmutated tree FAILS the gate (exit 1): the change broke an
existing proof. With `--drop-red-also-tests` (only for a machine that cannot run that proof; CI
never passes it) such a proof is dropped and listed instead, because a red test would "kill"
every mutant. Before `--also-test`, only the tests a pull request changed counted, so a line already
proven by a merged task test had to be proven a second time (2026-12-02: four pull requests each
lost a CI round to that).

Order per mutant: the selection above fixes WHICH commands judge a mutant; the order they run in
is a matter of time. The default order is the --test commands, fastest baseline first, then the
--also-test commands the same way. The command that last FAILED on a mutant of the same function
runs first for that function's next mutants (`killer_first`); a timeout is never remembered, and
a new function starts from the default order again. So `killed_by` names the first command that
did not pass in the order used, which can be an unchanged proof even where one of the pull
request's own tests would also have killed the mutant.
PRECONDITION: this cannot change which mutants survive only while each command's result does
not depend on which commands ran before it, on this mutant or an earlier one. A mutant survives
only when every selected command passes and is killed when any one fails; independent commands
give the same set of failures in any order. The gate has always relied on this: the default
order follows measured baseline times, which differ from run to run. CI's commands are separate
processes; one that needs another's leftovers is a defect in that proof. Commands coupled
through a shared file (one writes what another checks) can be killed or survive by order: pass
`--fixed-order` for those, which never moves a killer to the front. `commands_run` in the
JSON records how many commands each mutant was run against; a survivor's is always its whole
selection. Without the reordering, a function only an unchanged proof protects paid for every
passing proof before it on each of its mutants (2026-12-08: two pull requests' gates were
measured by their workers at 98 and 145 minutes against the job's 90, every mutant killed).
The reordering can also cost time: a remembered command that passes on a later mutant of its
function is one whole passing run before the command that kills it. And the KILLED / TIMEOUT
split can differ by order (both count as killed).

Exit: 0 = no unallowlisted survivor; 1 = survivor(s), or the tests are
already red on the unmutated tree; 2 = usage/configuration error (including
a dirty target file); 3 = the tree could not be restored byte-identical
(never expected; `git checkout -- <file>` recovers, since the gate refuses
to run on uncommitted target files); 130 = interrupted (tree restored).

Safety: the original bytes are restored in a `finally` block after every
mutant (signals masked while writing), verified byte-identical, and SIGINT/
SIGTERM/SIGHUP are converted into an exception so the restore always runs.
Test processes run in their own session and the whole process group is
killed on timeout/interrupt. Bytecode goes to a private PYTHONPYCACHEPREFIX
whose target-module .pyc files are deleted before every run, so a stale
.pyc can never mask a mutant (or the restored original). stdlib only (PyYAML
is used for a non-empty allowlist, already a dev dependency).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.product_truth_check import SOURCE_ROOTS  # noqa: E402

# Set to "1" in the environment of a test command only while it runs against a mutant (never
# for a baseline run). A slow proof may read it to exit non-zero at its first failed check: a
# mutant is killed by any failure, so the rest of the run adds nothing. It must never change a
# passing run or turn a failure into success.
MUTANT_ENV = "MUTATION_GATE_MUTANT"

# The gate mutates production Python beyond product_truth_check's SOURCE_ROOTS: every package
# under packages/ (security, litellm_client, storage, ...) and the gate/sync scripts under
# scripts/ are production code too. A narrower root set made the gate pass vacuously
# ("targets=[]") on PRs that only touched them (FTF-0902 round 4, 2026-10-06).
# The gate never mutates itself.
# `infra` holds code the placement runs (database and bucket one-shots, the MLflow gate): it is
# production code although it is not an application source root.
MUTATION_ROOTS = sorted(set(SOURCE_ROOTS) | {"packages", "scripts", "infra"})
# Tracked Python that is deliberately outside the roots: build and planning tooling, editor
# skills and documentation. Anything else outside the roots fails the gate's own test, so a new
# production tree cannot stay unmutated unnoticed.
NOT_PRODUCT_PREFIXES = ("tools/", ".claude/", "docs/")
_SELF = "scripts/mutation_gate.py"

DEFAULT_ALLOWLIST = "docs/certifications/mutation-allowlist.yaml"
OPERATORS = ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "M9", "M10")
_METHOD_SWAPS = {
    "strip": ("lstrip", "rstrip"),
    "lstrip": ("strip",),
    "rstrip": ("strip",),
    "casefold": ("lower",),
}
GUARD_CALL = re.compile(r"^(_?validate|_?check|_?require|_?verify|_?assert|_?ensure|_?guard)")
_FLIP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}
_ATOMS = (ast.Name, ast.Constant, ast.Attribute, ast.Call, ast.Subscript, ast.Dict, ast.List)
_SIMPLE_TYPES = {"str", "int", "float", "bool"}
_FuncDef = ast.FunctionDef | ast.AsyncFunctionDef
_Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.Attribute


class UsageError(Exception):
    """Bad invocation or configuration -> exit 2."""


class GateInterrupted(BaseException):
    """Raised from a signal handler so every `finally` restore still runs."""


class IntegrityError(Exception):
    """A target file could not be restored byte-identical -> exit 3."""


@dataclass
class Mutant:
    file: str
    function: str
    operator: str
    line: int
    summary: str
    start: int
    end: int
    replacement: bytes
    status: str = "PENDING"
    killed_by: str | None = None
    commands_run: int = 0
    duration_s: float = 0.0
    allowlisted: bool = False
    allowlist_reason: str | None = None
    output_tail: str | None = None

    def apply(self, original: bytes) -> bytes:
        return original[: self.start] + self.replacement + original[self.end :]

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["replacement"] = self.replacement.decode("utf-8", "replace")
        return d


# --------------------------------------------------------------------------
# git helpers
# --------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise UsageError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def repo_root(cwd: Path) -> Path:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise UsageError("not inside a git repository")
    return Path(proc.stdout.strip())


def is_test_path(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return (
        "tests" in parts[:-1]
        or "test" in parts[:-1]
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def under_source_roots(rel: str) -> bool:
    if rel == _SELF:
        return False
    return any(rel == r or rel.startswith(r.rstrip("/") + "/") for r in MUTATION_ROOTS)


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines(root: Path, base: str, rel: str) -> set[int]:
    out = _git(root, "diff", "-U0", "--no-color", "--no-ext-diff", f"{base}...HEAD", "--", rel)
    lines: set[int] = set()
    for raw in out.splitlines():
        m = _HUNK.match(raw)
        if not m:
            continue
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if count == 0:  # pure deletion: mark the lines on both sides of it
            lines.update({start, start + 1})
        else:
            lines.update(range(start, start + count))
    return lines


def select_targets(root: Path, base: str, files: list[str] | None) -> dict[str, set[int] | None]:
    """{repo-relative path: changed new-side lines, or None for whole file}."""
    targets: dict[str, set[int] | None] = {}
    if files:
        for f in files:
            p = Path(f)
            abs_p = (p if p.is_absolute() else Path.cwd() / p).resolve()
            try:
                rel = abs_p.relative_to(root.resolve()).as_posix()
            except ValueError as exc:
                raise UsageError(f"--files: {f} is outside the repository") from exc
            if not (root / rel).is_file():
                raise UsageError(f"--files: {rel} does not exist")
            if not rel.endswith(".py"):
                raise UsageError(f"--files: {rel} is not a .py file")
            if not under_source_roots(rel) or is_test_path(rel):
                raise UsageError(
                    f"--files: {rel} is not production code under MUTATION_ROOTS {MUTATION_ROOTS}"
                )
            targets[rel] = None
        return targets
    _git(root, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    names = _git(root, "diff", "--name-only", "--diff-filter=AMR", f"{base}...HEAD").splitlines()
    for rel in sorted(n.strip() for n in names if n.strip()):
        if rel.endswith(".py") and under_source_roots(rel) and not is_test_path(rel):
            targets[rel] = changed_lines(root, base, rel)
    return targets


def refuse_dirty(root: Path, rels: list[str]) -> None:
    if not rels:
        return
    status = _git(root, "status", "--porcelain", "--", *rels)
    if status.strip():
        raise UsageError(
            "refusing to run: target file(s) have uncommitted changes -- commit or stash "
            "first so the original is always recoverable:\n" + status.rstrip()
        )


# --------------------------------------------------------------------------
# mutant generation
# --------------------------------------------------------------------------


def _line_starts(src: bytes) -> list[int]:
    starts = [0]
    for line in src.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def _short(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _render(node: ast.expr) -> str:
    text = ast.unparse(node)
    return text if isinstance(node, _ATOMS) else f"({text})"


def _annotation_type(ann: ast.expr | None) -> str | None:
    if ann is None:
        return None
    if isinstance(ann, ast.Name) and ann.id in _SIMPLE_TYPES:
        return ann.id
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        try:
            return _annotation_type(ast.parse(ann.value, mode="eval").body)
        except SyntaxError:
            return None
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        sides = [_annotation_type(ann.left), _annotation_type(ann.right)]
        nones = [isinstance(s, ast.Constant) and s.value is None for s in (ann.left, ann.right)]
        if any(nones):
            return next((s for s in sides if s), None)
    if (
        isinstance(ann, ast.Subscript)
        and isinstance(ann.value, ast.Name)
        and ann.value.id == "Optional"
    ):
        return _annotation_type(ann.slice)
    return None


def _expr_type(e: ast.expr, env: dict[str, str]) -> str | None:
    if isinstance(e, ast.Constant):
        v = e.value
        if isinstance(v, bool):
            return "bool"
        for name, typ in (("str", str), ("int", int), ("float", float)):
            if isinstance(v, typ):
                return name
        return None
    if isinstance(e, ast.JoinedStr):
        return "str"
    if isinstance(e, ast.Compare | ast.BoolOp) or (
        isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not)
    ):
        return "bool"
    if isinstance(e, ast.Call) and isinstance(e.func, ast.Name):
        if e.func.id in _SIMPLE_TYPES:
            return e.func.id
        if e.func.id == "len":
            return "int"
    if isinstance(e, ast.Name):
        return env.get(e.id)
    return None


def _own_nodes(func: _FuncDef) -> Iterator[ast.AST]:
    """Every node in func's body, not descending into nested defs/classes."""
    stack: list[ast.AST] = list(func.body)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                stack.append(child)


def _type_env(func: _FuncDef) -> dict[str, str]:
    env: dict[str, str] = {}
    a = func.args
    for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
        t = _annotation_type(arg.annotation)
        if t:
            env[arg.arg] = t
    nodes = sorted(
        (n for n in _own_nodes(func) if isinstance(n, ast.Assign | ast.AnnAssign)),
        key=lambda n: (n.lineno, n.col_offset),
    )
    for n in nodes:
        if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
            t = _annotation_type(n.annotation) or (_expr_type(n.value, env) if n.value else None)
            if t:
                env.setdefault(n.target.id, t)
        elif isinstance(n, ast.Assign) and len(n.targets) == 1:
            tgt = n.targets[0]
            if isinstance(tgt, ast.Name):
                t = _expr_type(n.value, env)
                if t:
                    env.setdefault(tgt.id, t)
    return env


def _local_names(func: _FuncDef) -> set[str]:
    names: set[str] = set()
    for n in _own_nodes(func):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            names.add(n.id)
    return names


def _early_return_value(func: _FuncDef) -> str:
    params = {a.arg for a in [*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs]}
    local_only = _local_names(func) - params
    returns = sorted(
        (n for n in _own_nodes(func) if isinstance(n, ast.Return) and n.value is not None),
        key=lambda n: (n.lineno, n.col_offset),
    )
    for r in returns:
        v = r.value
        assert v is not None
        if isinstance(v, ast.Constant):
            return ast.unparse(v)
        root = v
        while isinstance(root, ast.Attribute):
            root = root.value
        if isinstance(root, ast.Name) and root.id not in local_only:
            # a parameter, a global, or an enum member like Capability.UNKNOWN:
            # bound at the top of the function, so the mutant is a real
            # fail-open return and not a trivially-crashing UnboundLocalError.
            return ast.unparse(v)
    return "None"


def _is_str_method_ref(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "str"
        and node.attr in _METHOD_SWAPS
    )


class _Collector:
    """Walk a module, attributing each node to its innermost function."""

    def __init__(self, tree: ast.Module) -> None:
        self.items: list[tuple[ast.AST, _Scope, str]] = []
        self.funcs: list[tuple[_FuncDef, str]] = []
        self._visit_block(tree.body, [], None)

    def _visit_block(self, nodes: list[ast.stmt], scope: list[str], fn: _Scope | None) -> None:
        for n in nodes:
            self._visit(n, scope, fn)

    def _visit(self, node: ast.AST, scope: list[str], fn: _Scope | None) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for d in node.decorator_list:
                self._visit(d, scope, fn)
            for d in [*node.args.defaults, *[k for k in node.args.kw_defaults if k]]:
                self._visit(d, scope, fn)
            qual = ".".join([*scope, node.name])
            self.funcs.append((node, qual))
            self._visit_block(node.body, [*scope, node.name], node)
            return
        if isinstance(node, ast.ClassDef):
            self._visit_block(node.body, [*scope, node.name], None)
            return
        if isinstance(node, ast.JoinedStr):
            return  # f-string internals have unreliable positions on 3.11
        if fn is None and _is_str_method_ref(node):
            # `str.strip` used as a value in a module-level table: its own scope.
            assert isinstance(node, ast.Attribute)
            self.items.append((node, node, ".".join([*scope, f"<str.{node.attr}@{node.lineno}>"])))
            return
        if isinstance(node, ast.Lambda) and fn is None:
            # A lambda outside any def (a dispatch-table entry) is its own scope.
            inner = [*scope, f"<lambda@{node.lineno}>"]
            self._visit(node.body, inner, node)
            return
        if fn is not None:
            self.items.append((node, fn, ".".join(scope)))
        for child in ast.iter_child_nodes(node):
            self._visit(child, scope, fn)


def _func_lines(fn: _Scope) -> range:
    first = min([fn.lineno, *[d.lineno for d in getattr(fn, "decorator_list", [])]])
    return range(first, (fn.end_lineno or fn.lineno) + 1)


def normalized_constants(tree: ast.Module) -> frozenset[str]:
    """Module-level names bound exactly once, to a string literal that is already normalized.

    For such a name N, `N.strip().lower()` is the same string as `N`, so the M9 mutant on that
    operand cannot change behaviour: it is equivalent by construction and is not generated. The
    rule is deliberately narrow. The name must have one binding in the whole module (no second
    assignment, parameter, loop target, import, `global` or `nonlocal` of the same name anywhere)
    and that binding must be a plain top-level assignment of a `str` literal S with
    `S.strip().lower() == S`. An imported constant, an attribute, a local or a rebound name
    still gets the mutant.
    """
    bindings: dict[str, int] = {}

    def bind(name: str | None) -> None:
        if name:
            bindings[name] = bindings.get(name, 0) + 1

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            bind(node.id)
        elif isinstance(node, ast.arg):
            bind(node.arg)
        elif isinstance(node, ast.alias):
            bind((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bind(node.name)
        elif isinstance(node, ast.ExceptHandler):
            bind(node.name)
        elif isinstance(node, ast.Global | ast.Nonlocal):
            for name in node.names:
                bind(name)
        elif isinstance(node, ast.MatchAs | ast.MatchStar):
            bind(node.name)
        elif isinstance(node, ast.MatchMapping):
            bind(node.rest)
    found: set[str] = set()
    for stmt in tree.body:
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            target, value = stmt.target, stmt.value
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and value.value.strip().lower() == value.value
            and bindings.get(target.id) == 1
        ):
            found.add(target.id)
    return frozenset(found)


def generate_mutants(
    rel: str, source: bytes, lines: set[int] | None, operators: tuple[str, ...] = OPERATORS
) -> list[Mutant]:
    tree = ast.parse(source, filename=rel)
    normalized = normalized_constants(tree)
    baseline_dump = ast.dump(tree)
    starts = _line_starts(source)
    col = _Collector(tree)

    def in_scope(fn: _Scope) -> bool:
        return lines is None or any(ln in lines for ln in _func_lines(fn))

    def span(node: ast.AST) -> tuple[int, int]:
        n: Any = node
        return starts[n.lineno - 1] + n.col_offset, starts[n.end_lineno - 1] + n.end_col_offset

    out: list[Mutant] = []
    seen: set[bytes] = set()

    def add(op: str, node: ast.AST, qual: str, summary: str, s: int, e: int, rep: str) -> None:
        if op not in operators:
            return
        m = Mutant(rel, qual, op, getattr(node, "lineno", 0), summary, s, e, rep.encode())
        mutated = m.apply(source)
        if mutated in seen:
            return
        try:
            if ast.dump(ast.parse(mutated)) == baseline_dump:
                return  # equivalent at the AST level -- not a real mutant
        except SyntaxError:
            return
        seen.add(mutated)
        out.append(m)

    def expr_mut(op: str, node: ast.expr, qual: str, new: ast.expr, note: str = "") -> None:
        s, e = span(node)
        rep = _render(new)
        summ = note or f"{_short(ast.unparse(node), 40)} -> {_short(rep, 40)}"
        add(op, node, qual, summ, s, e, rep)

    for fn, qual in col.funcs:
        if not in_scope(fn) or not fn.body:
            continue
        body = fn.body
        first = body[0]
        is_doc = (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        )
        value = _early_return_value(fn)
        if is_doc and len(body) == 1:
            s, e = span(first)
            line_start = starts[first.lineno - 1]
            indent = source[line_start : line_start + first.col_offset].decode()
            if indent.strip():
                continue
            add(
                "M3",
                fn,
                qual,
                f"insert `return {_short(value, 40)}` first",
                e,
                e,
                f"\n{indent}return {value}",
            )
            continue
        target = body[1] if is_doc else first
        line_start = starts[target.lineno - 1]
        indent_b = source[line_start : line_start + target.col_offset]
        if indent_b.strip():
            continue  # body shares the `def` line: no safe insertion point
        line = source[line_start : starts[target.lineno]]
        nl = "\r\n" if line.endswith(b"\r\n") else "\n"
        add(
            "M3",
            fn,
            qual,
            f"insert `return {_short(value, 40)}` first",
            line_start,
            line_start,
            f"{indent_b.decode()}return {value}{nl}",
        )

    envs: dict[int, dict[str, str]] = {}

    for node, owner, qual in col.items:
        if not in_scope(owner):
            continue
        if isinstance(node, ast.Raise):
            s, e = span(node)
            add("M1", node, qual, f"{_short(ast.unparse(node), 45)} -> pass", s, e, "pass")
        elif isinstance(node, ast.If):
            if any(isinstance(b, ast.Raise | ast.Return) for b in node.body):
                s, e = span(node.test)
                add(
                    "M2",
                    node,
                    qual,
                    f"if {_short(ast.unparse(node.test), 40)} -> if False",
                    s,
                    e,
                    "False",
                )
        elif isinstance(node, ast.Compare):
            for i, cop in enumerate(node.ops):
                flipped = _FLIP.get(type(cop))
                if flipped is None:
                    continue
                ops = list(node.ops)
                ops[i] = flipped()
                expr_mut("M4", node, qual, ast.Compare(node.left, ops, node.comparators))
            operands = [node.left, *node.comparators]
            for i, cop in enumerate(node.ops):
                sides: tuple[tuple[int, int], ...]
                if isinstance(cop, ast.Eq | ast.NotEq):
                    sides = ((i, i + 1), (i + 1, i))
                elif isinstance(cop, ast.In | ast.NotIn):
                    # `x in S`: only the probe is normalized, the container stays as is.
                    sides = ((i, i + 1),)
                else:
                    continue
                for j, k in sides:
                    operand, peer = operands[j], operands[k]
                    if not isinstance(operand, ast.Name | ast.Attribute):
                        continue
                    if isinstance(operand, ast.Name) and operand.id in normalized:
                        continue  # equivalent by construction, see normalized_constants
                    if isinstance(peer, ast.Constant) and not isinstance(peer.value, str):
                        continue
                    wrapped = ast.Call(
                        ast.Attribute(
                            ast.Call(ast.Attribute(operand, "strip", ast.Load()), [], []),
                            "lower",
                            ast.Load(),
                        ),
                        [],
                        [],
                    )
                    new_ops = list(operands)
                    new_ops[j] = wrapped
                    expr_mut(
                        "M9",
                        node,
                        qual,
                        ast.Compare(new_ops[0], node.ops, new_ops[1:]),
                        f"{ast.unparse(operand)} -> {ast.unparse(operand)}.strip().lower()",
                    )
        elif isinstance(node, ast.BoolOp):
            flipped_op: ast.boolop = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            expr_mut("M5", node, qual, ast.BoolOp(flipped_op, node.values))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            expr_mut(
                "M5",
                node,
                qual,
                node.operand,
                f"not {_short(ast.unparse(node.operand), 40)} -> drop `not`",
            )
        elif isinstance(node, ast.Expr):
            call = node.value.value if isinstance(node.value, ast.Await) else node.value
            if isinstance(call, ast.Call):
                f = call.func
                name = (
                    f.id
                    if isinstance(f, ast.Name)
                    else f.attr
                    if isinstance(f, ast.Attribute)
                    else ""
                )
                if GUARD_CALL.match(name):
                    s, e = span(node)
                    add("M6", node, qual, f"{_short(ast.unparse(node), 45)} -> pass", s, e, "pass")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            for alt in _METHOD_SWAPS.get(node.func.attr, ()):
                swapped = ast.Call(
                    ast.Attribute(node.func.value, alt, ast.Load()), node.args, node.keywords
                )
                expr_mut("M10", node, qual, swapped, f".{node.func.attr}() -> .{alt}()")
        elif _is_str_method_ref(node):
            assert isinstance(node, ast.Attribute)
            for alt in _METHOD_SWAPS[node.attr]:
                expr_mut(
                    "M10",
                    node,
                    qual,
                    ast.Attribute(node.value, alt, ast.Load()),
                    f"str.{node.attr} -> str.{alt}",
                )
        elif (
            isinstance(node, ast.Return)
            and node.value is not None
            and isinstance(owner, ast.FunctionDef | ast.AsyncFunctionDef)
        ):
            env = envs.setdefault(id(owner), _type_env(owner))
            _return_mutants(node.value, qual, env, expr_mut)

    out.sort(key=lambda m: (m.file, m.line, m.operator, m.start))
    return out


def _hardcode(value: ast.expr, env: dict[str, str]) -> ast.expr | None:
    t = _expr_type(value, env)
    is_const = isinstance(value, ast.Constant)
    cv = value.value if isinstance(value, ast.Constant) else object()
    if t == "bool":
        return ast.Constant(not cv) if is_const else ast.UnaryOp(ast.Not(), value)
    if t == "str":
        return ast.Constant("y" if cv == "x" else "x")
    if t == "int":
        return ast.Constant(1 if cv == 0 else 0)
    if t == "float":
        return ast.Constant(1.0 if cv == 0.0 else 0.0)
    return None


def _return_mutants(value: ast.expr, qual: str, env: dict[str, str], expr_mut: Any) -> None:
    if isinstance(value, ast.Dict):
        for i, (k, v) in enumerate(zip(value.keys, value.values, strict=True)):
            if k is None:
                continue
            key = ast.unparse(k)
            new = _hardcode(v, env)
            if new is not None:
                expr_mut(
                    "M7",
                    v,
                    qual,
                    new,
                    f"{key}: {_short(ast.unparse(v), 25)} -> {_short(_render(new), 25)}",
                )
            keys = value.keys[:i] + value.keys[i + 1 :]
            vals = value.values[:i] + value.values[i + 1 :]
            expr_mut("M8", value, qual, ast.Dict(keys, vals), f"drop key {_short(key, 40)}")
    elif isinstance(value, ast.Call) and value.keywords:
        f = value.func
        fname = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
        for i, kw in enumerate(value.keywords):
            if kw.arg is None:
                continue
            new = _hardcode(kw.value, env)
            if new is not None:
                expr_mut(
                    "M7",
                    kw.value,
                    qual,
                    new,
                    f"{kw.arg}={_short(ast.unparse(kw.value), 25)} -> "
                    f"{_short(_render(new), 25)}",
                )
            if fname[:1].isupper():
                kws = value.keywords[:i] + value.keywords[i + 1 :]
                expr_mut(
                    "M8", value, qual, ast.Call(f, value.args, kws), f"drop {fname}({kw.arg}=...)"
                )


# --------------------------------------------------------------------------
# allowlist
# --------------------------------------------------------------------------


def load_allowlist(root: Path, path: str | None) -> list[dict[str, Any]]:
    explicit = path is not None
    p = root / (path or DEFAULT_ALLOWLIST)
    if not p.is_file():
        if explicit:
            raise UsageError(f"--allowlist {p} does not exist")
        return []
    text = p.read_text(encoding="utf-8")
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - pyyaml is a dev dependency
        raise UsageError("PyYAML is required to read the allowlist") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise UsageError(f"allowlist {p} is not valid YAML: {exc}") from exc
    if isinstance(data, dict):
        data = data.get("entries")
    if data is None:
        return []
    if not isinstance(data, list):
        raise UsageError(f"allowlist {p}: `entries` must be a list")
    entries: list[dict[str, Any]] = []
    for i, e in enumerate(data):
        if not isinstance(e, dict):
            raise UsageError(f"allowlist {p} entry {i}: must be a mapping")
        for k in ("file", "function", "operator", "reason"):
            if not isinstance(e.get(k), str) or not e[k].strip():
                raise UsageError(f"allowlist {p} entry {i}: `{k}` must be a non-empty string")
        if e["operator"] not in OPERATORS:
            raise UsageError(f"allowlist {p} entry {i}: unknown operator {e['operator']!r}")
        if "line" in e and not (isinstance(e["line"], int) and not isinstance(e["line"], bool)):
            raise UsageError(f"allowlist {p} entry {i}: `line` must be an integer")
        entries.append(e)
    return entries


def match_allowlist(m: Mutant, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    for e in entries:
        if (e["file"], e["function"], e["operator"]) != (m.file, m.function, m.operator):
            continue
        if "line" in e and e["line"] != m.line:
            continue
        return e
    return None


# --------------------------------------------------------------------------
# running
# --------------------------------------------------------------------------


_BLOCK = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _write_masked(path: Path, data: bytes) -> None:
    masked = hasattr(signal, "pthread_sigmask")
    if masked:
        old = signal.pthread_sigmask(signal.SIG_BLOCK, _BLOCK)
    try:
        path.write_bytes(data)
    finally:
        if masked:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


def restore(path: Path, original: bytes) -> None:
    for _ in range(2):
        _write_masked(path, original)
        if path.read_bytes() == original:
            return
    raise IntegrityError(f"{path} could not be restored byte-identical")


def _clear_pyc(prefix: Path, stems: set[str]) -> None:
    for stem in stems:
        for pyc in prefix.rglob(f"{stem}.*.pyc"):
            pyc.unlink(missing_ok=True)


def run_command(
    cmd: str, root: Path, env: dict[str, str], timeout: float
) -> tuple[str, float, str]:
    """Return (verdict, seconds, output tail): PASS, FAIL or TIMEOUT."""
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    verdict = "FAIL"
    try:
        out, _ = proc.communicate(timeout=timeout)
        verdict = "PASS" if proc.returncode == 0 else "FAIL"
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        out, _ = proc.communicate()
        verdict = "TIMEOUT"
    except BaseException:
        _kill_group(proc)
        proc.communicate()
        raise
    tail = "\n".join(out.decode("utf-8", "replace").splitlines()[-15:])
    return verdict, time.monotonic() - t0, tail


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


_TEST_FILE = re.compile(r"(?<![\w./-])((?:tests|apps|workers|packages|evals)/[\w./-]+\.py)\b")


def test_file_of(cmd: str) -> str | None:
    """The repository-relative test file a --test command runs, or None."""
    m = _TEST_FILE.search(cmd)
    return m.group(1) if m else None


def references_module(test_text: str, rel: str) -> bool:
    """True when a test file's text references the module at repository path `rel`."""
    if rel in test_text:
        return True
    dotted = rel[: -len(".py")].replace("/", ".")
    if dotted.endswith(".__init__"):
        dotted = dotted[: -len(".__init__")]
    names = [dotted]
    if dotted.startswith("apps.api."):  # API tests import `app.x`, with apps/api on sys.path
        names.append(dotted[len("apps.api.") :])
    for name in names:
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w])", test_text):
            return True
        package, _, stem = name.rpartition(".")
        if package and re.search(
            rf"from\s+{re.escape(package)}\s+import\s*\(?[^)]*?\b{re.escape(stem)}\b",
            test_text,
            re.S,
        ):
            return True
    return False


def tests_for(
    rel: str, commands: list[str], texts: dict[str, str | None], seconds: dict[str, float]
) -> list[str]:
    """The commands to run against a mutant of `rel`, fastest baseline first."""
    chosen = [
        cmd
        for cmd in commands
        if texts.get(cmd) is None or references_module(texts[cmd] or "", rel)
    ]
    if not any(texts.get(cmd) is not None for cmd in chosen):
        chosen = list(commands)  # no test file references the module: every command runs
    return sorted(chosen, key=lambda cmd: seconds.get(cmd, 0.0))


def also_tests_for(rel: str, also: list[str], texts: dict[str, str | None]) -> list[str]:
    """The --also-test commands that judge a mutant of `rel`: only those whose file names it.

    Unlike --test there is no fallback: an unchanged proof that never references the module is
    not evidence for it, so it never runs against that module's mutants.
    """
    return [cmd for cmd in also if references_module(texts.get(cmd) or "", rel)]


def killer_first(chosen: list[str], killer: str | None) -> list[str]:
    """`chosen` with `killer` moved to the front; unchanged when it is None or not selected.

    It only reorders: every entry of `chosen` is returned exactly once (a repeated command keeps
    its repeats) and nothing is added, so a command that was not selected for the mutant's
    module never judges it.
    """
    if killer is None or killer not in chosen:
        return list(chosen)
    at = chosen.index(killer)
    return [killer, *chosen[:at], *chosen[at + 1 :]]


def _sample(mutants: list[Mutant], cap: int) -> list[Mutant]:
    if cap <= 0 or len(mutants) <= cap:
        return mutants
    if cap == 1:
        return mutants[:1]
    idx = sorted({round(i * (len(mutants) - 1) / (cap - 1)) for i in range(cap)})
    return [mutants[i] for i in idx]


def _row(m: Mutant) -> str:
    status = m.status + ("*" if m.allowlisted else "")
    return f"{status:<10} {m.operator:<3} {m.file}:{m.line:<5} {m.function:<34} {m.summary}"


def _on_signal(signum: int, _frame: Any) -> None:
    raise GateInterrupted(signum)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--base", default="origin/main", help="diff base (default origin/main)")
    ap.add_argument(
        "--test",
        action="append",
        required=True,
        metavar="CMD",
        help="test command (shell); repeatable; non-zero exit = mutant killed",
    )
    ap.add_argument(
        "--also-test",
        action="append",
        default=[],
        metavar="CMD",
        help="an unchanged proof (shell command naming its test file); repeatable. It judges "
        "only the mutants of modules its file references and is dropped when it references no "
        "mutated module. One that references a mutated module and is not green on the unmutated "
        "tree fails the gate: the change broke an existing proof",
    )
    ap.add_argument(
        "--drop-red-also-tests",
        action="store_true",
        help="do not fail on an --also-test that is red on the unmutated tree; drop it, list it "
        "at the end, and judge mutants without it. Only for a local environment that cannot run "
        "that proof (say so in the pull request); CI never passes this",
    )
    ap.add_argument(
        "--files",
        nargs="+",
        metavar="PATH",
        help="mutate every function in these files instead of the diff vs --base",
    )
    ap.add_argument("--timeout", type=float, default=300.0, help="seconds per test command")
    ap.add_argument(
        "--max-mutants",
        type=int,
        default=200,
        help="cap; evenly samples across the generated mutants (0 = no cap)",
    )
    ap.add_argument("--allowlist", default=None, help=f"default {DEFAULT_ALLOWLIST}")
    ap.add_argument(
        "--operators", default=",".join(OPERATORS), help="comma-separated subset of M1..M10"
    )
    ap.add_argument(
        "--fixed-order",
        action="store_true",
        help="never run the last killer of a function first; for test commands whose result "
        "depends on which commands ran before them (see 'Order per mutant' above)",
    )
    ap.add_argument("--json", dest="json_out", default=None, help="write full results here")
    ap.add_argument("--dry-run", action="store_true", help="list mutants, run nothing")
    ap.add_argument(
        "--all-tests-per-mutant",
        action="store_true",
        help="run every --test against every mutant instead of the tests referencing its module",
    )
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    for sig in _BLOCK:
        signal.signal(sig, _on_signal)
    t_start = time.monotonic()
    try:
        return _run(args, t_start)
    except UsageError as exc:
        print(f"mutation_gate: usage error: {exc}", file=sys.stderr)
        return 2
    except IntegrityError as exc:
        print(
            f"mutation_gate: INTEGRITY FAILURE: {exc} -- run `git checkout -- <file>`",
            file=sys.stderr,
        )
        return 3
    except (GateInterrupted, KeyboardInterrupt):
        print("mutation_gate: interrupted -- tree restored", file=sys.stderr)
        return 130


def _run(args: argparse.Namespace, t_start: float) -> int:
    ops = tuple(o.strip().upper() for o in args.operators.split(",") if o.strip())
    bad = [o for o in ops if o not in OPERATORS]
    if bad or not ops:
        raise UsageError(f"--operators: unknown {bad or 'empty'}; choose from {OPERATORS}")
    if args.timeout <= 0 or args.max_mutants < 0:
        raise UsageError("--timeout must be > 0 and --max-mutants >= 0")
    root = repo_root(Path.cwd())
    targets = select_targets(root, args.base, args.files)
    refuse_dirty(root, list(targets))
    allow = load_allowlist(root, args.allowlist)

    originals: dict[str, bytes] = {rel: (root / rel).read_bytes() for rel in targets}
    generated: list[Mutant] = []
    for rel, lines in targets.items():
        try:
            generated.extend(generate_mutants(rel, originals[rel], lines, ops))
        except SyntaxError as exc:
            raise UsageError(f"{rel} does not parse: {exc}") from exc
    mutants = _sample(generated, args.max_mutants)

    print(
        f"mutation_gate: base={args.base} mode={'files' if args.files else 'diff'} "
        f"targets={list(targets) or '[]'}"
    )
    print(
        f"mutation_gate: {len(generated)} mutants generated, {len(mutants)} to run"
        + (
            f" (capped by --max-mutants {args.max_mutants})"
            if len(mutants) < len(generated)
            else ""
        )
    )
    if args.dry_run:
        for m in mutants:
            print(_row(m))
        _write_json(args, root, targets, [], mutants, generated, t_start)
        return 0
    if not mutants:
        print("mutation_gate: nothing to mutate (no changed function under MUTATION_ROOTS) -- PASS")
        _write_json(args, root, targets, [], mutants, generated, t_start)
        return 0

    with tempfile.TemporaryDirectory(prefix="mutation-gate-pyc-") as pyc_dir:
        env = dict(os.environ, PYTHONPYCACHEPREFIX=pyc_dir)
        env.pop(MUTANT_ENV, None)  # a baseline is always a complete run
        mutant_env = dict(env, **{MUTANT_ENV: "1"})
        stems = {Path(rel).stem for rel in targets}
        baseline = []
        for cmd in args.test:
            verdict, secs, tail = run_command(cmd, root, env, args.timeout)
            baseline.append({"test": cmd, "verdict": verdict, "duration_s": round(secs, 2)})
            print(f"baseline   {verdict:<7} {secs:6.1f}s  {cmd}")
            if verdict != "PASS":
                print(
                    f"mutation_gate: BASELINE RED -- tests fail on the unmutated tree; "
                    f"the gate cannot judge them.\n{tail}"
                )
                _write_json(args, root, targets, baseline, mutants, generated, t_start)
                return 1
        also_texts: dict[str, str | None] = {}
        red_also: list[tuple[str, str]] = []
        seconds_also: dict[str, float] = {}
        for cmd in dict.fromkeys(c for c in args.also_test if c not in args.test):
            test_file = test_file_of(cmd)
            test_path = root / test_file if test_file else None
            text = (
                test_path.read_text(encoding="utf-8", errors="replace")
                if test_path is not None and test_path.is_file()
                else None
            )
            if text is None or not any(references_module(text, rel) for rel in targets):
                print(f"also-test  DROPPED (references no mutated module)  {cmd}")
                continue
            verdict, secs, _ = run_command(cmd, root, env, args.timeout)
            baseline.append(
                {"test": cmd, "verdict": verdict, "duration_s": round(secs, 2), "also": True}
            )
            seconds_also[cmd] = secs
            if verdict != "PASS":
                # Not this change's proof: its own CI step judges it. It cannot judge mutants.
                print(f"also-test  DROPPED (baseline {verdict}) {secs:6.1f}s  {cmd}")
                red_also.append((cmd, verdict))
                continue
            print(f"also-test  {verdict:<7} {secs:6.1f}s  {cmd}")
            also_texts[cmd] = text
        if red_also:
            # An unchanged proof that names a changed module and fails before any mutation is an
            # existing proof this change broke (or one this machine cannot run). Dropping it with
            # one line let exactly that through a local run (2026-12-02: a changed CLI signature
            # broke another task's proof, the gate reported 18 of 18 killed, CI's gate was red).
            print(
                f"mutation_gate: {len(red_also)} ALSO-TEST(S) RED ON THE UNMUTATED TREE -- each "
                "references a module this change touches and fails before any mutation:"
            )
            for cmd, verdict in red_also:
                print(f"  {verdict:<7} {cmd}")
            if not args.drop_red_also_tests:
                print(
                    "mutation_gate: run them and fix the break. Only if this machine cannot run "
                    "one of them, pass --drop-red-also-tests and say so in the pull request."
                )
                _write_json(args, root, targets, baseline, mutants, generated, t_start)
                return 1
            print("mutation_gate: --drop-red-also-tests given: they judge no mutant in this run.")
        texts: dict[str, str | None] = {}
        for cmd in args.test:
            test_file = None if args.all_tests_per_mutant else test_file_of(cmd)
            test_path = root / test_file if test_file else None
            texts[cmd] = (
                test_path.read_text(encoding="utf-8", errors="replace")
                if test_path is not None and test_path.is_file()
                else None
            )
        seconds = {str(b["test"]): float(str(b["duration_s"])) for b in baseline}
        seconds.update(seconds_also)
        per_file = {
            # The default order: the change's own tests first, then the unchanged proofs, each
            # fastest first. The loop below may move one remembered command to the front.
            rel: tests_for(rel, list(args.test), texts, seconds)
            + sorted(
                also_tests_for(rel, list(also_texts), also_texts),
                key=lambda cmd: seconds.get(cmd, 0.0),
            )
            for rel in targets
        }
        for rel, chosen in per_file.items():
            print(f"tests      {len(chosen)}/{len(args.test) + len(also_texts)} for {rel}")
        # The last command that FAILED on a mutant of the same function. A timeout is never
        # remembered: trying a command that hangs first would cost, not save.
        function_killer: dict[tuple[str, str], str] = {}
        for i, m in enumerate(mutants, 1):
            path = root / m.file
            original = originals[m.file]
            t0 = time.monotonic()
            try:
                _write_masked(path, m.apply(original))
                m.status = "SURVIVED"
                killer = None if args.fixed_order else function_killer.get((m.file, m.function))
                for cmd in killer_first(per_file[m.file], killer):
                    _clear_pyc(Path(pyc_dir), stems)
                    verdict, _, tail = run_command(cmd, root, mutant_env, args.timeout)
                    m.commands_run += 1
                    if verdict != "PASS":
                        m.status = "KILLED" if verdict == "FAIL" else "TIMEOUT"
                        m.killed_by, m.output_tail = cmd, tail
                        if verdict == "FAIL":
                            function_killer[(m.file, m.function)] = cmd
                        break
            finally:
                restore(path, original)
                _clear_pyc(Path(pyc_dir), stems)
            m.duration_s = round(time.monotonic() - t0, 2)
            if m.status == "SURVIVED":
                entry = match_allowlist(m, allow)
                if entry is not None:
                    m.allowlisted, m.allowlist_reason = True, str(entry["reason"])
            print(f"[{i:>3}/{len(mutants)}] {_row(m)}  ({m.duration_s:.1f}s)", flush=True)

    for rel, original in originals.items():
        if (root / rel).read_bytes() != original:
            raise IntegrityError(f"{rel} differs from its original after the run")
    if _git(root, "status", "--porcelain", "--", *targets).strip():
        raise IntegrityError("target files show as modified in git after the run")

    survivors = [m for m in mutants if m.status == "SURVIVED" and not m.allowlisted]
    allowed = [m for m in mutants if m.status == "SURVIVED" and m.allowlisted]
    killed = sum(m.status == "KILLED" for m in mutants)
    timeouts = sum(m.status == "TIMEOUT" for m in mutants)
    score = 100.0 * (killed + timeouts) / len(mutants)
    print("\nOPERATOR  FILE:LINE  FUNCTION  MUTATION -- survivors (tests stayed GREEN):")
    for m in survivors + allowed:
        print("  " + _row(m) + (f"   [allowlisted: {m.allowlist_reason}]" if m.allowlisted else ""))
    if not survivors and not allowed:
        print("  (none)")
    print(
        f"\nmutation_gate: {len(mutants)} run | {killed} KILLED | {timeouts} TIMEOUT | "
        f"{len(survivors)} SURVIVED | {len(allowed)} SURVIVED-allowlisted | "
        f"score {score:.1f}% | {time.monotonic() - t_start:.1f}s"
    )
    _write_json(args, root, targets, baseline, mutants, generated, t_start)
    if survivors:
        print(
            "mutation_gate: FAIL -- strengthen the tests until each survivor is KILLED, or "
            f"record a reviewed equivalent mutant in {DEFAULT_ALLOWLIST}"
        )
        return 1
    print("mutation_gate: PASS")
    return 0


def _write_json(
    args: argparse.Namespace,
    root: Path,
    targets: dict[str, set[int] | None],
    baseline: list[dict[str, Any]],
    mutants: list[Mutant],
    generated: list[Mutant],
    t_start: float,
) -> None:
    if not args.json_out:
        return
    counts = {s: sum(m.status == s for m in mutants) for s in ("KILLED", "TIMEOUT", "SURVIVED")}
    counts["SURVIVED_ALLOWLISTED"] = sum(m.allowlisted for m in mutants)
    doc = {
        "base": args.base,
        "mode": "files" if args.files else "diff",
        "head": _git(root, "rev-parse", "HEAD").strip(),
        "targets": {k: (sorted(v) if v is not None else "all") for k, v in targets.items()},
        "tests": args.test,
        "fixed_order": bool(args.fixed_order),
        "baseline": baseline,
        "generated": len(generated),
        "run": len(mutants),
        "summary": counts,
        "runtime_s": round(time.monotonic() - t_start, 2),
        "mutants": [m.to_json() for m in mutants],
    }
    Path(args.json_out).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
