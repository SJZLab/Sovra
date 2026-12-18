#!/usr/bin/env python3
"""ci_policy.py -- CI change classification, relay policy and the single CI verdict.

Three subcommands, each run by .github/workflows/ci.yml from the BASE branch's copy of this
file (never the PR's own copy), so the code under review cannot rewrite the rules it is judged by:

  classify      Decide the verification scope of a pull request from the files it changes.
                "tracker" = every changed file is a tracker/record file that no integration test
                reads (QUEUE.md, PROGRESS.md, docs/certifications/** except the mutation
                allowlist, docs/progress/**, the spec-matrix/tracker mirrors). Anything else,
                any unknown file, an empty base, or any error = "full". The gate job (lint, type
                check, every unit and tests/tasks proof, the spec/product-truth/data-exposure
                gates) runs in BOTH scopes; "tracker" only skips the service-backed
                integration jobs. "focused" = a `ci-focus: <job>` line in the PR body narrows a
                full run to the gate plus the named integration jobs, for iterating on one
                failing job; ci-verdict always FAILS a focused run, so it is never a merge pass.

  relay-policy  Machine checks for "[relay]" PRs: one open PR per item (the oldest open PR owns
                the item), no edits to Control-plane or governance files, no CERTIFIED flips in
                the spec-matrix, and no log-only PRs (shift logs / submissions with no work).

  verdict       The one result to read. Fails on any failed or cancelled job, on any skipped job
                without a documented exemption, and on any workflow job missing from the
                aggregation. Writes an evidence record bound to the merge candidate, head, base,
                workflow file hash, change set hash, runner image and every job's result.

Stdlib only: the classify/verdict jobs install nothing.
"""

from __future__ import annotations

import argparse
import ast
import collections
import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

# Top-level job ids in a workflow file: two-space indented keys under `jobs:`.
JOB_HEADER = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")

# --- classify -------------------------------------------------------------------------------

# Files that are records about the work, not inputs to any integration test. Verified on
# 2026-10-07: no file under tests/integration, apps/, workers/ or packages/ opens any of them
# (the only mentions are comments/docstrings). The gate job still validates all of them.
TRACKER_EXACT = {
    "QUEUE.md",
    "PROGRESS.md",
    "docs/spec-matrix.yaml",
    "docs/implementation/TRACKER.json",
    "spec/tasks.json",
}
TRACKER_PREFIXES = ("docs/certifications/", "docs/progress/")
# Inside a tracker prefix but an input to a gate: always full scope.
NOT_TRACKER = {"docs/certifications/mutation-allowlist.yaml"}


def is_tracker_file(path: str) -> bool:
    if path in NOT_TRACKER:
        return False
    return path in TRACKER_EXACT or path.startswith(TRACKER_PREFIXES)


def classify_files(files: list[str]) -> tuple[str, str]:
    """Return (scope, reason). Fails toward "full"."""
    if not files:
        return "tracker", "empty change set (claim commit): nothing for integration jobs to test"
    other = [f for f in files if not is_tracker_file(f)]
    if other:
        shown = ", ".join(other[:5]) + (" ..." if len(other) > 5 else "")
        return "full", f"{len(other)} non-tracker file(s) changed: {shown}"
    return "tracker", f"all {len(files)} changed file(s) are tracker/record files"


FOCUS_LINE = re.compile(r"^[ \t]*ci-focus:[ \t]*(\S.*)$", re.M | re.I)


def parse_focus(body: str, integration_jobs: list[str]) -> tuple[list[str], list[str]]:
    """`ci-focus: job-a, job-b` lines in the PR body -> (known integration jobs, unknown names).

    A focused run executes the gate plus only the named integration jobs, so one failing
    integration job can be iterated on without re-running the other ~45 each push. It is
    never a merge verdict: ci-verdict always fails a focused run (see evaluate)."""
    names: list[str] = []
    for m in FOCUS_LINE.finditer(body or ""):
        names += [n for n in re.split(r"[\s,]+", m.group(1).strip()) if n]
    known = sorted({n for n in names if n in integration_jobs})
    unknown = sorted({n for n in names if n not in integration_jobs})
    return known, unknown


RUN_LINE = re.compile(r"^[ \t]*ci-run:[ \t]*(\S.*)$", re.M | re.I)
FULL_LINE = re.compile(r"^[ \t]*ci-full[ \t]*$", re.M | re.I)
# A change to one of these can move the result of every job, so the whole suite runs.
FULL_RUN_FILES = {
    "scripts/ci_policy.py",
    "pyproject.toml",
    "uv.lock",
    "package.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
}
TEST_PATH = re.compile(r"(?:tests|apps/web/tests)/[\w./-]+\.(?:py|ts)")
MODULE_NAME = re.compile(r"\b(?:apps|workers|packages|evals)(?:\.[A-Za-z_]\w*)+")
# The app entry point is imported by nearly every API test; a new router mount there is covered by
# the item's own job, so it does not select every job.
SELECT_IGNORED_MODULES = {"apps/api/app/main"}


# Most integration tests put apps/api on sys.path and import the API as `app.<package>...`.
API_IMPORT = re.compile(r"^[ \t]*(?:from|import)[ \t]+(app(?:\.[A-Za-z_]\w*)+)", re.M)
# A TypeScript test names what it exercises by relative import.
TS_IMPORT = re.compile(r"""from\s+["'](\.{1,2}/[^"']+)["']""")


def _module_prefixes(test_text: str, test_path: str = "") -> set[str]:
    """Source path prefixes a test file names: `apps.api.app.x.y` -> `apps/api/app/x/y`,
    `from app.x import y` -> `apps/api/app/x`, and (TypeScript) `../components/x` resolved
    against the test file's own directory."""
    prefixes = {m.group(0).replace(".", "/") for m in MODULE_NAME.finditer(test_text)}
    prefixes |= {"apps/api/" + m.group(1).replace(".", "/") for m in API_IMPORT.finditer(test_text)}
    if test_path.endswith((".ts", ".tsx")):
        base = os.path.dirname(test_path)
        prefixes |= {
            os.path.normpath(os.path.join(base, m.group(1))) for m in TS_IMPORT.finditer(test_text)
        }
    return prefixes - SELECT_IGNORED_MODULES


def _path_value(node: ast.expr, env: dict[str, tuple[str, ...]], here: tuple[str, ...]):
    """The repo-relative path parts a simple path expression evaluates to, or None.

    Understood: `Path(__file__)`, `.resolve()`, `.absolute()`, `.parent`, `.parents[N]`,
    `.with_name("x")`, `.joinpath("a", "b")`, `<path> / "a/b"`, and names bound to such paths
    earlier at module level. Anything else -- or a path that climbs above the repository root, or
    uses `..` -- is not resolved."""
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Name)
            and func.id == "Path"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "__file__"
        ):
            return here
        if not isinstance(func, ast.Attribute) or node.keywords:
            return None
        base = _path_value(func.value, env, here)
        literals = [a.value for a in node.args if isinstance(a, ast.Constant)]
        if base is None or len(literals) != len(node.args):
            return None
        if func.attr in ("resolve", "absolute") and not node.args:
            return base
        if func.attr == "with_name" and len(literals) == 1 and isinstance(literals[0], str):
            return _join(base[:-1], literals[0]) if base else None
        if func.attr == "joinpath" and literals and all(isinstance(x, str) for x in literals):
            return _join(base, *literals)
        return None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _path_value(node.value, env, here)
        return base[:-1] if base else None
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, int)
    ):
        base = _path_value(node.value.value, env, here)
        up = node.slice.value + 1
        return base[:-up] if base is not None and 0 < up <= len(base) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        base = _path_value(node.left, env, here)
        if base is not None and isinstance(node.right, ast.Constant):
            if isinstance(node.right.value, str):
                return _join(base, node.right.value)
    return None


def _join(base: tuple[str, ...], *parts: str):
    segments = [seg for part in parts for seg in part.split("/") if seg not in ("", ".")]
    return None if ".." in segments else (*base, *segments)


def _read_paths(test_text: str, test_path: str) -> set[str]:
    """GOV-F18: repository files a test reads through simple module-level path constants
    (`ROOT = Path(__file__).resolve().parents[2]`, `INVENTORY = ROOT / "infra/x.yaml"`), so a
    change to such a file selects the job that runs the test, though the test never spells the
    file's whole path. Only file-like paths (a name with a suffix) count: a bare directory such as
    the repository root would select the job for every change under it."""
    try:
        tree = ast.parse(test_text)
    except (SyntaxError, ValueError):
        return set()
    here = tuple(seg for seg in test_path.split("/") if seg)
    env: dict[str, tuple[str, ...]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        if isinstance(target, ast.Name):
            resolved = _path_value(value, env, here)
            if resolved is not None:
                env[target.id] = resolved
    return {"/".join(parts) for parts in env.values() if parts and "." in parts[-1]}


def select_jobs(
    files: list[str],
    workflow_text: str,
    base_workflow_text: str | None,
    body: str,
    integration_jobs: list[str],
    root: Path = Path("."),
) -> tuple[list[str], list[str]]:
    """Integration jobs a pull request runs -> (selected, unknown `ci-run:` names).

    A job is selected when (a) its block in ci.yml is new or changed, (b) its block names a changed
    file, (c) a test file its block runs names a changed source module or (GOV-F18) reads a changed
    file through a module-level path constant, or (d) the PR body lists it on a `ci-run:` line.
    Everything else waits for the nightly full run on main. Selection can only add jobs to the
    gate; it never removes a gate check."""
    _, head_blocks = _job_blocks(workflow_text)
    base_blocks = _job_blocks(base_workflow_text)[1] if base_workflow_text is not None else None
    sources = [re.sub(r"\.(?:py|tsx?|jsx?)$", "", f) for f in files]
    selected: set[str] = set()
    for job in integration_jobs:
        block = head_blocks.get(job, "")
        if base_blocks is not None and base_blocks.get(job) != block:
            selected.add(job)
            continue
        if any(f in block for f in files):
            selected.add(job)
            continue
        prefixes: set[str] = set()
        reads: set[str] = set()
        for test in sorted(set(TEST_PATH.findall(block))):
            try:
                text = (root / test).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            prefixes |= _module_prefixes(text, test)
            reads |= _read_paths(text, test)
        if any(f in reads for f in files):
            selected.add(job)
            continue
        if any(
            s == p or s.startswith(p + "/") or p.startswith(s + "/")
            for s in sources
            for p in prefixes
        ):
            selected.add(job)
    names: list[str] = []
    for m in RUN_LINE.finditer(body or ""):
        names += [n for n in re.split(r"[\s,]+", m.group(1).strip()) if n]
    selected |= {n for n in names if n in integration_jobs}
    unknown = sorted({n for n in names if n not in integration_jobs})
    return sorted(selected), unknown


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def changed_files(base: str, head: str = "HEAD") -> list[str]:
    out = git("diff", "--name-only", "--no-renames", f"{base}...{head}")
    return sorted(line for line in out.splitlines() if line.strip())


def write_output(**kv: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for k, v in kv.items():
            fh.write(f"{k}={v}\n")


def cmd_classify(args: argparse.Namespace) -> int:
    focus: list[str] = []
    try:
        if args.event != "pull_request":
            scope, reason, files = "full", f"event {args.event!r} is not pull_request", []
        else:
            files = changed_files(args.base)
            scope, reason = classify_files(files)
            if scope == "full" and args.workflow:
                workflow_text = Path(args.workflow).read_text()
                integration = [
                    j for j in workflow_jobs(workflow_text) if j.endswith("-integration")
                ]
                body = os.environ.get("PR_BODY", "")
                focus, unknown = parse_focus(body, integration)
                for name in unknown:
                    print(f"::warning::ci-focus names no integration job {name!r}; ignored")
                if focus:
                    scope = "focused"
                    reason = (
                        f"ci-focus in the PR body: only {', '.join(focus)} of the integration jobs "
                        "run; this run can never pass ci-verdict"
                    )
                elif os.environ.get("PR_DRAFT", "").strip().lower() == "true":
                    # A draft cannot be merged, so its pushes get the gate only. Marking the PR
                    # ready starts the run that can pass ci-verdict.
                    scope = "draft"
                    reason = (
                        "draft PR: the gate runs, the integration jobs wait until the PR is "
                        "marked ready; this run can never pass ci-verdict"
                    )
                elif FULL_LINE.search(body) or FULL_RUN_FILES.intersection(files):
                    reason = "full run: ci-full in the PR body or a suite-wide input changed"
                else:
                    try:
                        rel = os.path.relpath(args.workflow)
                        base_workflow: str | None = git("show", f"{args.base}:{rel}")
                    except Exception:  # no base copy (new workflow file): no block comparison
                        base_workflow = None
                    focus, unknown = select_jobs(
                        files, workflow_text, base_workflow, body, integration
                    )
                    for name in unknown:
                        print(f"::warning::ci-run names no integration job {name!r}; ignored")
                    scope = "pr"
                    reason = (
                        f"change-scoped run: the gate plus {len(focus)} of {len(integration)} "
                        "integration jobs touched by this change; the nightly full run on main "
                        "covers the rest"
                    )
    except Exception as exc:  # any doubt -> widest scope, never a silent narrow run
        scope, reason, files, focus = (
            "full",
            f"classification error, running everything: {exc}",
            [],
            [],
        )
    digest = hashlib.sha256("\n".join(files).encode()).hexdigest()
    print(
        json.dumps(
            {
                "scope": scope,
                "reason": reason,
                "focus": focus,
                "files": files,
                "files_sha256": digest,
            },
            indent=2,
        )
    )
    write_output(
        scope=scope,
        reason=reason.replace("\n", " "),
        files_sha256=digest,
        files_count=str(len(files)),
        # Space-padded so the workflow's contains() matches whole job names only.
        focus=" " + " ".join(focus) + " ",
    )
    return 0


# --- relay-policy ---------------------------------------------------------------------------

# A slice id may carry a letter (P2a), a named sub-slice (P4c-B, P4c-B2) and a fix suffix
# (P2-F1). Each is its own item: "FTF-0809-P2a" must not read as "FTF-0809-P2" (2026-12-02: an
# open P2a pull request made the P2 pull request fail as a duplicate). GOV-F18: an id may also
# carry more hyphenated words before that suffix (FTF-TEST-PYTEST-F1, FTF-BYOC-KIND-F3); they are
# part of the id up to the first word that starts a suffix (F<n>, P<n>[x], A<n>, UI), so
# "FTF-TEST-PYTEST-F1" and "FTF-TEST-TMPDIR-F1" are distinct items, not both "FTF-TEST"
# (2026-12-18: the first collided with an open pull request for the second).
_ITEM_SUFFIX = r"(?:F\d+|P\d+[A-Z]?(?:-[A-Z]\d?)?(?:-F\d+)?|A\d+|UI)"
_ITEM_SUFFIX_START = r"(?:F\d+|P\d+[A-Z]?|A\d+|UI)(?![0-9A-Z])"
ITEM_ID = re.compile(
    rf"FTF-[0-9A-Z]+(?:-(?!{_ITEM_SUFFIX_START})[0-9A-Z]+)*(?:-{_ITEM_SUFFIX})?(?![0-9A-Z])",
    re.I,
)

# Control-plane / governance files a [relay] PR must never change (CLAUDE.md "Relay is
# execution-only", "Governance PRs", Law 4). QUEUE.md stays allowed: a relay parks an item there.
RELAY_FORBIDDEN_EXACT = {
    "CLAUDE.md",
    "CLAUDE.md.sha256",
    "PROGRESS.md",
    "docs/certifications/queue.md",
    "docs/certifications/ledger.md",
    "docs/certifications/mutation-allowlist.yaml",
    "docs/CONTROL_PLANE_MODES.md",
    "docs/operations/routines.md",
    "scripts/ci_policy.py",
    "scripts/mutation_gate.py",
    "scripts/product_truth_check.py",
    "scripts/data_exposure_check.py",
    "scripts/validate_spec.py",
    "scripts/check_test_harness.py",
    # The proofs of this file (the judging script is the base copy; its tests are not relay work).
    "tests/unit/test_ci_policy.py",
    # The Law 18 end-state judge and its two proofs (a migration and a weaker judge in one PR).
    "tests/security/rls_end_state.py",
    "tests/integration/test_rls_end_state.py",
    "tests/unit/test_rls_end_state_rules.py",
}
RELAY_FORBIDDEN_PREFIXES = (".github/workflows/",)
# The relay is told to add its new test as a CI job (Relay STEP 5), so ci.yml alone is allowed,
# but only additively: see ci_yml_violations.
CI_WORKFLOW = ".github/workflows/ci.yml"
LOG_ONLY_PREFIXES = ("docs/progress/", "docs/certifications/submissions/")
CERT_FLIP = re.compile(
    r"^\+\s*(certification_state:\s*CERTIFIED|proof_state:\s*L2-CERTIFIED)\b", re.M
)


def item_ids(title: str) -> set[str]:
    return {m.upper() for m in ITEM_ID.findall(title or "")}


def is_relay_title(title: str) -> bool:
    return (title or "").strip().lower().startswith("[relay]")


def _job_blocks(text: str) -> tuple[str, dict[str, str]]:
    """(everything outside `jobs:` entries, {job id: its full text})."""
    lines = text.splitlines(keepends=True)
    head: list[str] = []
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    in_jobs = False
    for line in lines:
        if line.startswith("jobs:"):
            in_jobs = True
            head.append(line)
            continue
        if in_jobs and line.strip() and not line.startswith((" ", "#")):
            in_jobs, current = False, None
        m = JOB_HEADER.match(line) if in_jobs else None
        if m:
            current = m.group(1)
            blocks[current] = []
        if current is not None:
            blocks[current].append(line)
        else:
            head.append(line)
    return "".join(head), {k: "".join(v).rstrip("\n") for k, v in blocks.items()}


def _additive_only(before: str, after: str) -> str | None:
    """None if `after` is `before` plus whole new list items (steps, or `needs` entries) only;
    otherwise a description of the first non-additive change. Every inserted line must be part of
    a list item: a line that starts one, or text indented under it. A job-level key that follows
    an inserted step (`permissions:`, `continue-on-error:`, `name:`) is not."""
    a, b = before.splitlines(), after.splitlines()
    for op, i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if op != "insert":
            return (
                f"line {i1 + 1} changed or removed: {a[i1].strip()[:80] if i1 < len(a) else ''!r}"
            )
        added = b[j1:j2]
        if not added[0].startswith("      - "):
            return f"inserted text does not start a new step/list item: {added[0].strip()[:80]!r}"
        for line in added:
            if line and not line.startswith(("      - ", "        ")):
                return f"inserted line is not part of a step/list item: {line.strip()[:80]!r}"
            if STEP_NEVER_FAILS in line:
                return f"inserted step may not set {STEP_NEVER_FAILS}: {line.strip()[:80]!r}"
        nxt = a[i1] if i1 < len(a) else ""
        if nxt and not (nxt.startswith("      - ") or re.match(r"^    \S", nxt)):
            return f"inserted inside an existing step, before: {nxt.strip()[:80]!r}"
    return None


# The jobs that decide scope, policy, the mutation result and the verdict. A step added to one of
# them runs in the same workspace as the job's own steps and could rewrite what those steps read
# (the base copy of this script, the allowlist, the test selection), so a [relay] PR may not add
# one: the first three stay byte-identical, and the verdict job may only gain `needs` entries.
FROZEN_JOBS = ("classify", "relay-policy", "mutation-gate")
VERDICT_JOB = "ci-verdict"
NEEDS_ITEM = re.compile(r"^      - ([A-Za-z0-9_-]+)$")
PLAIN_JOB_HEADER = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_-]*):$")
# Words YAML 1.1 reads as a boolean or null: as a job id they are not the string they look like.
YAML_WORDS = frozenset({"null", "true", "false", "yes", "no", "on", "off", "y", "n"})
# The job-level keys a job added by a [relay] PR may use: the ones ordinary jobs here use. Not
# among them, on purpose: `permissions` (the workflow's token is read-only; with `checks: write` a
# job could post a check run), `name` (a job named like the verdict job shows up as a second,
# later check of that name), `continue-on-error` (a failed job would report success), `uses`,
# `secrets`, `concurrency` and `environment`.
NEW_JOB_KEYS = frozenset(
    {
        "runs-on",
        "needs",
        "if",
        "timeout-minutes",
        "env",
        "services",
        "steps",
        "strategy",
        "defaults",
        "container",
        "outputs",
    }
)
PLAIN_JOB_KEY = re.compile(r"^    ([A-Za-z-]+):(?: .*)?$")
STEP_NEVER_FAILS = "continue-on-error"


def _new_job_problems(job: str, body: str) -> list[str]:
    """A job a [relay] PR adds: its keys sit at indent 4, each a plain `key:` from NEW_JOB_KEYS.
    Checked on the text, so a quoted, flow-style or otherwise respelled key is refused rather
    than read."""
    lines = [ln for ln in body.split("\n")[1:] if ln.strip() and not ln.lstrip(" ").startswith("#")]
    if not lines:
        return [f"ci.yml: new job {job!r} has no body"]
    problems: list[str] = []
    first = len(lines[0]) - len(lines[0].lstrip(" "))
    if first != 4:
        problems.append(f"ci.yml: new job {job!r} does not start with a job-level key at indent 4")
    for line in lines:
        if STEP_NEVER_FAILS in line:
            problems.append(f"ci.yml: new job {job!r} may not set {STEP_NEVER_FAILS}")
        if len(line) - len(line.lstrip(" ")) != 4:
            continue
        m = PLAIN_JOB_KEY.match(line)
        if not m or m.group(1) not in NEW_JOB_KEYS:
            problems.append(
                f"ci.yml: new job {job!r} has a job-level line a [relay] PR may not add: "
                f"{line.strip()[:60]!r}"
            )
    return problems


def _text_shape(text: str) -> list[str]:
    """What the line-based comparison below relies on, checked on the head a [relay] PR proposes.

    The comparison splits lines the way Python does and finds jobs by a plain `  id:` line. YAML
    disagrees with both in corners: a form feed, NEL or U+2028 is a line break to Python and not
    to YAML (text after one, inside a comment, would be read here as a job header and hide the
    real job from the comparison), a no-break space survives where a space is stripped, and a
    key written `"id":`, `id :` or `? id` is a job to YAML and not to this file. So the head must
    use only printable characters, spaces and newlines, every line at job level must be a plain
    `  id:` header or a comment, and no job id may appear twice."""
    problems: list[str] = []
    odd = sorted({c for c in text if c not in " \n" and (c.isspace() or not c.isprintable())})
    if odd:
        shown = ", ".join(f"U+{ord(c):04X}" for c in odd[:5])
        problems.append(
            "ci.yml: contains a character that is not printable text, a space or a newline "
            f"({shown}); tabs, carriage returns and other separators are refused"
        )
    lines = text.split("\n")
    seen: dict[str, int] = {}
    in_jobs = False
    for line in lines:
        if line == "jobs:":
            in_jobs = True
            continue
        if not in_jobs or not line.strip() or line.lstrip(" ").startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_jobs = False  # a top-level key: the header comparison judges it
            continue
        if indent >= 4:
            continue
        m = PLAIN_JOB_HEADER.match(line)
        if not m or m.group(1).lower() in YAML_WORDS:
            problems.append(
                f"ci.yml: line at job level is not a plain `  job-id:` header: {line[:60]!r}"
            )
        else:  # GitHub compares job ids without regard to case
            seen[m.group(1).lower()] = seen.get(m.group(1).lower(), 0) + 1
    problems += [f"ci.yml: job {job!r} is defined {n} times" for job, n in seen.items() if n > 1]
    return problems


def _needs_only(before: str, after: str, new_jobs: set[str]) -> str | None:
    """None if `after` is `before` plus new entries in its block-form `needs:` list, each naming
    once a job this PR adds; otherwise a description of the first other change."""
    a, b = before.split("\n"), after.split("\n")
    if "    needs:" not in a:
        return "it has no block-form `needs:` list"
    start = a.index("    needs:")
    end = start + 1
    while end < len(a) and NEEDS_ITEM.match(a[end]):
        end += 1
    added: list[str] = []
    for op, i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if op != "insert":
            return f"line {i1 + 1} changed or removed: {a[i1].strip()[:80]!r}"
        if not start < i1 <= end:
            return f"text inserted outside the `needs:` list: {b[j1].strip()[:80]!r}"
        for line in b[j1:j2]:
            m = NEEDS_ITEM.match(line)
            if not m or m.group(1) not in new_jobs:
                return (
                    "inserted line is not a `needs` entry naming a job this PR adds: "
                    f"{line.strip()[:80]!r}"
                )
            added.append(m.group(1))
    repeated = sorted({j for j in added if added.count(j) > 1})
    if repeated:
        return f"`needs` entry added more than once: {', '.join(repeated)}"
    return None


# A [relay] PR's inserted lines are each whole steps, but YAML reads a quoted scalar or a flow
# collection on across line breaks: a quote opened in a line inserted before an existing step and
# closed in a line inserted after it turns that step into string content.
def _close_quote(line: str, start: int) -> int | None:
    """The index just after the quoted scalar that opens at `start`, or None if the line ends
    first. Double quotes escape with a backslash; single quotes by doubling."""
    quote, i = line[start], start + 1
    while i < len(line):
        if quote == '"' and line[i] == "\\":
            i += 2
            continue
        if line[i] == quote:
            if quote == "'" and line[i + 1 : i + 2] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return None


def _scan_line(line: str) -> tuple[bool, int | None]:
    """Read one YAML line outside any block scalar: (True if it starts a quoted scalar or a flow
    collection, `[` or `{`, that it does not finish; the column a block scalar (`|`, `>`) it
    starts must be indented past, or None). A quote inside a plain scalar (`run: echo "x`)
    opens nothing."""
    i, depth, expect_value = len(line) - len(line.lstrip(" ")), 0, True
    parent = token = i
    while i < len(line):
        c = line[i]
        nxt = line[i + 1 : i + 2]
        if expect_value:
            if c == " ":
                i += 1
                continue
            token = i
            if c in "-?" and nxt in ("", " "):  # a list entry or a complex key
                parent, i = i, i + 1
            elif c in "&!":  # an anchor or a tag: the value follows it
                while i < len(line) and line[i] != " ":
                    i += 1
            elif c in "\"'":
                end = _close_quote(line, i)
                if end is None:
                    return True, None
                i, expect_value = end, False
            elif c in "[{":
                depth, i = depth + 1, i + 1
            elif c in "|>" and depth == 0:
                return False, parent
            elif c == "#":
                break
            else:
                expect_value = False
            continue
        if c == "#" and line[i - 1] == " ":
            break
        if c == ":" and (depth or nxt in ("", " ")):  # in a flow, `"k":"v"` is a pair too
            expect_value, parent = True, token
        elif depth and c == ",":
            expect_value = True
        elif depth and c in "]}":
            depth -= 1
        i += 1
    return depth > 0, None


def _lines_left_open(text: str) -> list[str]:
    """The lines of `text`, outside block scalars, that open a quoted or flow value and do not
    close it (see _scan_line). A block scalar's content is every following line that is blank
    or indented past the column its header line gives."""
    found: list[str] = []
    block: int | None = None
    for line in text.split("\n"):
        indent = len(line) - len(line.lstrip(" "))
        if block is not None and (not line.strip() or indent > block):
            continue
        left_open, block = _scan_line(line)
        if left_open:
            found.append(line)
    return found


def ci_yml_violations(base_text: str, head_text: str) -> list[str]:
    """A [relay] PR may only ADD to ci.yml: new jobs, new steps, new `needs` entries. The
    workflow header (triggers, concurrency) and every existing line stay as they are, so an
    added step can never edit, weaken or skip an existing check. The governance jobs are
    stricter (FROZEN_JOBS, VERDICT_JOB): no step may be added to them at all. A job the PR adds
    uses only the job-level keys in NEW_JOB_KEYS: no `permissions`, `name` or
    `continue-on-error`."""
    problems: list[str] = _text_shape(head_text) if head_text != base_text else []
    base_open = collections.Counter(_lines_left_open(base_text))
    for line, count in collections.Counter(_lines_left_open(head_text)).items():
        if count > base_open[line]:
            problems.append(
                "ci.yml: an inserted line opens a quoted or flow value it does not close on the "
                f"same line: {line.strip()[:80]!r}"
            )
    base_head, base_jobs = _job_blocks(base_text)
    head_head, head_jobs = _job_blocks(head_text)
    if base_head.rstrip("\n") != head_head.rstrip("\n"):
        problems.append("ci.yml: the workflow header (on/concurrency/top-level keys) changed")
    new_jobs = set(head_jobs) - set(base_jobs)
    for job in sorted(new_jobs):
        problems.extend(_new_job_problems(job, head_jobs[job]))
    for job, body in base_jobs.items():
        if job not in head_jobs:
            problems.append(f"ci.yml: existing job {job!r} was removed")
            continue
        if job in FROZEN_JOBS:
            if body != head_jobs[job]:
                problems.append(
                    f"ci.yml: governance job {job!r} changed; a [relay] PR may not add to it"
                )
            continue
        if job == VERDICT_JOB:
            why = _needs_only(body, head_jobs[job], new_jobs)
            if why:
                problems.append(
                    f"ci.yml: governance job {job!r} may only gain `needs` entries: {why}"
                )
            continue
        why = _additive_only(body, head_jobs[job])
        if why:
            problems.append(f"ci.yml: existing job {job!r} was modified, not only extended: {why}")
    return problems


def relay_violations(
    title: str,
    number: int,
    files: list[str],
    spec_matrix_diff: str,
    open_prs: list[dict],
    ci_yml: tuple[str, str] | None = None,
) -> list[str]:
    """Pure policy: every violation, as text. Empty list = compliant.

    ci_yml = (base text, head text) of .github/workflows/ci.yml when the PR changes it."""
    problems: list[str] = []
    forbidden = [
        f
        for f in files
        if f != CI_WORKFLOW
        and (f in RELAY_FORBIDDEN_EXACT or f.startswith(RELAY_FORBIDDEN_PREFIXES))
    ]
    if forbidden:
        problems.append(
            "changes Control-plane/governance files a [relay] PR may not touch: "
            + ", ".join(forbidden)
        )
    if CI_WORKFLOW in files:
        if ci_yml is None:
            problems.append("ci.yml changed but its base/head text was not provided")
        else:
            problems.extend(ci_yml_violations(*ci_yml))
    if CERT_FLIP.search(spec_matrix_diff or ""):
        problems.append(
            "sets certification_state CERTIFIED / proof_state L2-CERTIFIED "
            "(Law 4: only the Control plane certifies)"
        )
    if files and all(f.startswith(LOG_ONLY_PREFIXES) for f in files):
        problems.append(
            "log-only PR: every change is a shift log or submission note, with no work; "
            "record the shift in the PR that does the work"
        )
    mine = item_ids(title)
    if not mine:
        problems.append("title names no FTF item ID, so the item cannot be owned")
    for pr in open_prs:
        other = int(pr["number"])
        if other == number or not is_relay_title(pr.get("title", "")):
            continue
        shared = mine & item_ids(pr.get("title", ""))
        if shared and other < number:
            problems.append(
                f"item(s) {', '.join(sorted(shared))} already owned by open PR #{other}; "
                "continue on that PR (or close it with a reason) instead of opening a second one"
            )
    return problems


def fetch_open_prs(repo: str, token: str) -> list[dict]:
    prs: list[dict] = []
    page = 1
    while True:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/pulls?state=open&per_page=100&page={page}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            batch = json.load(resp)
        prs.extend({"number": p["number"], "title": p["title"]} for p in batch)
        if len(batch) < 100:
            return prs
        page += 1


def ci_yml_base_text(base: str) -> str:
    """ci.yml as it was at the merge base of `base` and the checked-out commit.

    The checked-out commit is GitHub's test merge of the PR, and that merge can be older than the
    freshly fetched base branch. Compared with the tip of the base, a job another PR added in the
    meantime then reads as "removed" by this PR. What this PR changes is its diff against the
    merge base (the same `base...HEAD` rule `changed_files` uses), so that is the text it must
    only add to."""
    fork = git("merge-base", base, "HEAD").strip()
    return git("show", f"{fork}:{CI_WORKFLOW}")


def cmd_relay_policy(args: argparse.Namespace) -> int:
    if not is_relay_title(args.title):
        print("relay-policy: not a [relay] PR; nothing to check.")
        return 0
    files = changed_files(args.base)
    spec_diff = git("diff", f"{args.base}...HEAD", "--", "docs/spec-matrix.yaml")
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        print("::error::relay-policy needs GITHUB_TOKEN to check item ownership")
        return 1
    ci_yml = None
    if CI_WORKFLOW in files:
        ci_yml = (ci_yml_base_text(args.base), Path(CI_WORKFLOW).read_text())
    problems = relay_violations(
        args.title, args.number, files, spec_diff, fetch_open_prs(args.repo, token), ci_yml
    )
    for p in problems:
        print(f"::error::relay-policy: {p}")
    if not problems:
        print(
            f"relay-policy: compliant ({len(files)} file(s), items {sorted(item_ids(args.title))})."
        )
    return 1 if problems else 0


# --- verdict --------------------------------------------------------------------------------


def workflow_jobs(workflow_text: str) -> list[str]:
    """Top-level job ids of a workflow file (two-space indented keys under `jobs:`)."""
    jobs: list[str] = []
    in_jobs = False
    for line in workflow_text.splitlines():
        if line.startswith("jobs:"):
            in_jobs = True
            continue
        if in_jobs and line and not line.startswith((" ", "#")):
            in_jobs = False
        if in_jobs:
            m = JOB_HEADER.match(line)
            if m:
                jobs.append(m.group(1))
    return jobs


def skip_exemption(job: str, scope: str, is_relay: bool) -> str | None:
    """The documented reason a skipped job is acceptable, or None (= skipped is a failure)."""
    if job.endswith("-integration") and scope == "tracker":
        return "tracker-only change set: integration jobs test code that did not change"
    if job.endswith("-integration") and scope == "focused":
        return "not in ci-focus (the focused run itself fails the verdict)"
    if job.endswith("-integration") and scope == "draft":
        return "draft PR (the draft run itself fails the verdict)"
    if job.endswith("-integration") and scope == "pr":
        return "not touched by this change set; the nightly full run on main covers it"
    if job in {"mutation-gate", "relay-policy"} and not is_relay:
        return "runs only on [relay] PRs"
    return None


def evaluate(
    results: dict[str, str], expected: list[str], scope: str, is_relay: bool
) -> tuple[list[str], dict[str, str]]:
    problems: list[str] = []
    exempt: dict[str, str] = {}
    for job in expected:
        if job not in results:
            problems.append(
                f"job {job!r} is not aggregated by the verdict (add it to ci-verdict needs)"
            )
    for job, result in sorted(results.items()):
        if result == "success":
            continue
        if result == "skipped":
            why = skip_exemption(job, scope, is_relay)
            if why:
                exempt[job] = why
                continue
            problems.append(f"job {job!r} was skipped with no documented exemption")
        elif result == "cancelled":
            problems.append(f"job {job!r} was cancelled; a cancelled check is not a pass")
        else:
            problems.append(f"job {job!r} result is {result!r}")
    if scope == "focused":
        problems.append(
            "focused run (ci-focus in the PR body) verified only part of the change; "
            "remove the ci-focus line and push to get a merge verdict"
        )
    elif scope == "draft":
        problems.append(
            "draft run verified the gate only; mark the PR ready for review to get the full run "
            "and a merge verdict"
        )
    elif scope not in {"tracker", "full", "pr"}:
        problems.append(f"scope {scope!r} is unknown; classify must decide tracker, pr or full")
    return problems, exempt


def cmd_verdict(args: argparse.Namespace) -> int:
    needs = json.loads(Path(args.needs_json).read_text())
    results = {job: (data or {}).get("result", "missing") for job, data in needs.items()}
    workflow = Path(args.workflow).read_text()
    expected = [j for j in workflow_jobs(workflow) if j != args.self_job]
    is_relay = is_relay_title(args.title)
    problems, exempt = evaluate(results, expected, args.scope, is_relay)
    env = os.environ
    record = {
        "verdict": "fail" if problems else "pass",
        "problems": problems,
        "skipped_with_exemption": exempt,
        "jobs": results,
        "scope": args.scope,
        "scope_reason": args.scope_reason,
        "changed_files_sha256": args.files_sha256,
        "pr_number": args.number,
        "pr_is_relay": is_relay,
        "head_sha": args.head_sha,
        "base_sha": args.base_sha,
        "merge_candidate_sha": env.get("GITHUB_SHA", ""),
        "workflow_file": args.workflow,
        "workflow_sha256": hashlib.sha256(workflow.encode()).hexdigest(),
        "policy_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "run_id": env.get("GITHUB_RUN_ID", ""),
        "run_attempt": env.get("GITHUB_RUN_ATTEMPT", ""),
        "runner_image": f"{env.get('ImageOS', '')} {env.get('ImageVersion', '')}".strip(),
        "generated_at": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
    }
    Path(args.evidence).parent.mkdir(parents=True, exist_ok=True)
    Path(args.evidence).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    print(json.dumps(record, indent=2, sort_keys=True))
    for p in problems:
        print(f"::error::ci-verdict: {p}")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(
                f"## CI verdict: {record['verdict'].upper()}\n\n"
                f"scope `{args.scope}`: {args.scope_reason}\n\n"
            )
            for p in problems:
                fh.write(f"- FAIL: {p}\n")
            for job, why in sorted(exempt.items()):
                fh.write(f"- skipped `{job}`: {why}\n")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("classify")
    c.add_argument("--base", required=True)
    c.add_argument("--event", default="pull_request")
    c.add_argument("--workflow", default="", help="workflow file, for ci-focus job names")
    c.set_defaults(fn=cmd_classify)

    r = sub.add_parser("relay-policy")
    r.add_argument("--base", required=True)
    r.add_argument("--title", required=True)
    r.add_argument("--number", type=int, required=True)
    r.add_argument("--repo", required=True)
    r.set_defaults(fn=cmd_relay_policy)

    v = sub.add_parser("verdict")
    v.add_argument("--needs-json", required=True)
    v.add_argument("--workflow", required=True)
    v.add_argument("--self-job", default="ci-verdict")
    v.add_argument("--scope", required=True)
    v.add_argument("--scope-reason", default="")
    v.add_argument("--files-sha256", default="")
    v.add_argument("--title", default="")
    v.add_argument("--number", default="")
    v.add_argument("--head-sha", default="")
    v.add_argument("--base-sha", default="")
    v.add_argument("--evidence", required=True)
    v.set_defaults(fn=cmd_verdict)

    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
