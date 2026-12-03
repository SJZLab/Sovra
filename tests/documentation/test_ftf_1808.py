#!/usr/bin/env python3
"""
FTF-1808 -- GPU capacity runbook.

`docs/operations/gpu_capacity_runbook.md` tells an operator how to measure GPU capacity, size a job,
read the paid-start verdict, settle the cost and clean up, and what each "no" ends in. This test is
its Definition of Done: every command, route, field and code the page names is the real one on
main, and the branches that matter most are driven against the real code (CLAUDE.md Laws 5, 7, 11,
17).

Checks on the page (each one shown able to fail on a mutated copy, section F):
  1. Commands: every step's `argv` parses with the real `python -m workers.training` parser (every
     placeholder is a known one), and every command quoted in the prose is a prefix of a step's
     argv -- a renamed or removed command, or one the prose invents, turns this red.
  2. Routes: every route step (and every `GET|POST /api/...` in the prose) is mounted on the real
     API app with that method.
  3. Sources and results: every `path::Name` resolves to a real top-level object; every field a
     step tells the operator to read is a field of one of its real result dataclasses; a route
     step's dotted fields are read from a real response body (FTF-0703's `build_training_estimate`,
     the budget-policy route's own serializer). The verdict step must read the TOP-LEVEL
     `paid_start` (`allowed`, `allowed_device_uuids`, `reasons`): the per-device one only explains
     a device.
  4. Branches: every required branch is present, ends in a fail-closed terminal state, and its
     codes all belong to the real closed code set it names; every decision-table row naming a
     branch code ends in that branch's terminal state and no row claims success.
  5. No typed-in numbers: no digit in the prose outside task, section and law references and code
     identifiers, and no number words -- every number is read live from a step.
  6. Fail-closed and negative acceptance: the key sentences (insufficient GPU is an external
     blocker; the declared scale is never reduced unnoticed; the admission rule; the stop-lag hard
     stop; the SETTLED condition; cleanup is never closed by hand) are pinned verbatim, and any
     sentence about a stand-in (fake, simulated, CPU, placeholder ...), a smaller job (reduce,
     lower, halve, drop ...) or a way around a refusal (override, bypass, proceed ...) must be one
     of the sentences this proof has reviewed -- a new or reworded one turns it red.

Driven against the real code (section D; the codes observed must be the page's own):
  - no GPU: `python -m workers.training compute-inventory` on a host whose PATH has no
    `nvidia-smi` -> exit 3, BLOCKED with `blocked_external` and a `no_gpu` code;
  - a BYOC cluster without GPU capacity: the real provider's `provision` and `estimate` on a
    cluster with no GPU node -> `gpu_capacity_unavailable`, `blocked_external`, no Job created;
  - over budget: the real paid-start verdict on a budget whose headroom is below the worst case,
    and on a negative remaining budget -> not allowed, `budget_headroom_exceeded`;
  - stop-lag headroom: the real verdict on otherwise admissible inputs -> nothing admitted, the
    device's only reason `stop_lag_headroom_unknown` (FTF-H018 is not built; when it lands this
    goes red and the page must be updated);
  - inputs changed: an `expected_inputs_sha256` that no longer matches -> `estimate_inputs_changed`
    in the top-level verdict; no hardware profile -> BLOCKED `hardware_profile_unavailable`;
  - quota: the real FTF-0805 admission controls on a namespace without a ResourceQuota ->
    `resource_quota_missing`.

D1 runs the real CLI on a Linux host (CI): its host probe precedes the GPU probe, so on WSL2 or
macOS it answers the host code instead and D1 is red there, by design (no qualified host).

Fixtures come from the certified proofs of those items (tests/tasks/test_ftf_0703.py and
tests/tasks/test_ftf_0804.py), loaded as modules, so the inputs are the real typed ones.

Run directly: python3 tests/documentation/test_ftf_1808.py
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import workers.training.__main__ as worker  # noqa: E402
from workers.training import compute_estimation as ce  # noqa: E402

DOC = ROOT / "docs" / "operations" / "gpu_capacity_runbook.md"
CID = "FTF-1808"
# Every module and file the page cites is an input of this proof (scripts/ci_gate_step.py runs this
# step when one of them changes): workers/training/local_nvidia_provider.py,
# workers/training/byoc_kubernetes_provider.py, workers/training/compute_estimation.py,
# workers/training/actual_compute_cost.py, workers/training/verified_termination.py,
# workers/training/nvidia_environment_validation.py, apps/api/app/training/training_estimate.py,
# apps/api/app/training/training_estimate_routes.py, apps/api/app/budget/budget_policy_routes.py,
# tests/tasks/test_ftf_0703.py, tests/tasks/test_ftf_0804.py, tests/tasks/test_ftf_0103a.py,
# tests/tasks/test_ftf_0805.py, workers/training/provisioning_security_policies.py.
FIXTURE_TESTS = (
    "tests/tasks/test_ftf_0703.py",
    "tests/tasks/test_ftf_0804.py",
    "tests/tasks/test_ftf_0103a.py",
    "tests/tasks/test_ftf_0805.py",
)

PLACEHOLDERS = {
    "<GIB>": "1",
    "<GPUS>": "1",
    "<MIB>": "64",
    "<MILLICORES>": "100",
    "<SECONDS>": "60",
    "<ORG>": "11111111-1111-4111-8111-111111111111",
    "<PROJECT>": "22222222-2222-4222-8222-222222222222",
    "<EXPERIMENT>": "33333333-3333-4333-8333-333333333333",
    "<COST_PROFILE>": "44444444-4444-4444-8444-444444444444",
    "<JOB>": "55555555-5555-4555-8555-555555555555",
    "<LEASE>": "66666666-6666-4666-8666-666666666666",
    "<DEVICE_UUID>": "GPU-00000000-0000-0000-0000-000000000000",
    "<CONTEXT>": "kind-example",
    "<NAMESPACE>": "sovra-jobs",
    "<SERVICE_ACCOUNT>": "sovra-job",
    "<IMAGE>": "registry.example/image@sha256:" + "0" * 64,
    "<HOST:PORT>": "10.0.0.1:8080",
    "<KEY=VALUE>": "app=sovra-training-job",
    "<HOLDER>": "holder-1",
    # FTF-0802-F1: every cleanup names the lease's fencing epoch (a positive integer).
    "<EPOCH>": "7",
    "<JSON_ARRAY>": '["true"]',
    "<PROVIDER>": "local_nvidia",
    "<RECORD_KEY>": "a/b/c",
}
TERMINALS = {
    "BLOCKED",
    "BLOCKED_EXTERNAL",
    "REFUSED",
    "PAID_START_BLOCKED",
    "PENDING",
    "RECONCILIATION_REQUIRED",
}
REQUIRED_BRANCHES = {
    "no_gpu",
    "device_busy_or_small",
    "quota_missing",
    "byoc_no_capacity",
    "memory_does_not_fit",
    "over_budget",
    "stop_lag_unknown",
    "inputs_changed",
    "hardware_unavailable",
    "cost_blocked",
    "cost_pending",
    "cleanup_unverified",
}
NEGATIVE_ACCEPTANCE = (
    "Insufficient GPU is an external blocker",
    "The declared scale of a job is never reduced unnoticed",
)
# The fail-closed sentences an operator relies on, pinned verbatim (whitespace-normalised): a
# flipped or softened one turns this proof red.
FAIL_CLOSED = (
    "Nothing on this page lets an operator override a blocked verdict.",
    "A paid start is admitted only when `paid_start.allowed` is true, and only on a device listed"
    " in `paid_start.allowed_device_uuids`.",
    "Today every paid start is blocked with `stop_lag_headroom_unknown`.",
    "Treat it as a hard stop, not a warning.",
    "No operator action admits a paid start before FTF-H018 lands.",
    "It is SETTLED only when no pending reason remains",
    "A cleanup that cannot be verified stays RECONCILIATION_REQUIRED with its pending charge open.",
    "never close it by hand.",
)
# Words that can only appear in a sentence this proof has reviewed: a fake or simulated stand-in,
# a smaller job, or a way around a refusal. Every page sentence holding one must be in
# REVIEWED_SENTENCES (whitespace-normalised); any new or reworded one turns this proof red.
RISKY = re.compile(
    r"fake|simulat|placeholder|dummy|mock|stand-in|stub|synthetic|pretend|\bcpu\b|"
    r"\b(reduc\w*|lower\w*|shrink\w*|small\w*|fewer|cut\w*|downsiz\w*|halv\w*|half|drop\w*|"
    r"decreas\w*|trim\w*|less|scale down)\b|"
    r"overrid\w*|bypass\w*|proceed\w*|warning|ignor\w*|skip\w*|\bforce\w*|work around|"
    r"mark\w* .*complete",
    re.I,
)
REVIEWED_SENTENCES = frozenset(
    {
        "It is never permission to substitute fake training, a simulated GPU, a CPU run or a placeholder model artifact (CLAUDE.md Laws 11 and 17).",  # noqa: E501
        "It is never an operator alternative to use the simulated-GPU profile kept for pre-release evidence (`docs/certifications/gpu-owed.md`).",  # noqa: E501
        "The declared scale of a job is never reduced unnoticed.",
        "A smaller workload is a new experiment config with a new `config_sha256`, followed by a new estimate and a new paid-start verdict.",  # noqa: E501
        "Nothing on this page lets an operator override a blocked verdict.",
        "The cluster enforces the quota, not Sovra, and Sovra never raises or bypasses it.",
        "Treat it as a hard stop, not a warning.",
        "The operator's move is in the last column; none of the moves substitutes fake capacity or lowers the declared scale in place.",  # noqa: E501
        "Every qualified device busy or too small | `device-lease provision` | REFUSED (`no_device_with_capacity`, `device_busy`) | Wait for a verified release, or size a new experiment and re-estimate",  # noqa: E501
        "The cluster has no GPU capacity for the job | `byoc-kubernetes submit` / `estimate` | `BLOCKED_EXTERNAL` (`gpu_capacity_unavailable`) | Another validated cluster or namespace, or wait; never a CPU fallback",  # noqa: E501
        "Stop-lag headroom unknown | estimate route | paid start blocked (`stop_lag_headroom_unknown`) | None until FTF-H018; no override exists",  # noqa: E501
        "a smaller workload declared as a new experiment config, with a new `config_sha256`, a new estimate and a new paid-start verdict.",  # noqa: E501
        "It is not an alternative to lower a job's declared GPU count, epochs, sequence length or records in place, outside a new experiment config and a new estimate.",  # noqa: E501
    }
)
# Every digit in the prose is a figure unless it is one of these references; number words are
# figures too ("eight A100 cards"). Identifiers in backticks without spaces are code, not figures.
NUMBER_REFERENCES = re.compile(
    r"\b(?:FTF|CAP|AF)-[0-9A-Z]+(?:-[0-9A-Z]+)*\b|\b(?:Q|H)\d+\b|"
    r"\b[Ss]ections? \d+(?:\.\d+)?(?:[-–]\d+(?:\.\d+)?)?"
    r"(?:(?:, | and )\d+(?:\.\d+)?(?:[-–]\d+(?:\.\d+)?)?)*|"
    r"\bRelease 1\b|\bLaws \d+ and \d+\b|^#+ \d+\.|\(section \d+\)",
    re.M,
)
CODE_IDENTIFIER = re.compile(r"`[^`\s]+`")
NUMBER_WORDS = re.compile(
    r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|fifty|"
    r"sixty|hundred|thousand|million|billion|dozen|double|triple)\b",
    re.I,
)
# The fields the operator must read for a verdict: the admission is the top-level `paid_start`
# (the per-device one only explains a device), and the budget's own amounts.
REQUIRED_READS = {
    "paid_start_verdict": {
        "paid_start.allowed",
        "paid_start.allowed_device_uuids",
        "paid_start.reasons",
    },
    "budget_policy": {"total_amount", "reserved_amount", "available_amount"},
}
TERMINAL_LABEL = {
    "BLOCKED_EXTERNAL": "`BLOCKED_EXTERNAL`",
    "BLOCKED": "BLOCKED",
    "REFUSED": "REFUSED",
    "PAID_START_BLOCKED": "paid start blocked",
    "PENDING": "PENDING",
    "RECONCILIATION_REQUIRED": "RECONCILIATION_REQUIRED",
}
# An "Ends in" cell never claims success.
SUCCESS_WORDS = re.compile(r"\b(ALLOWED|ADMITTED|SETTLED|CLEARED|AVAILABLE|SUPPORTED)\b|success")
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n\||\n- ")
BLOCK = re.compile(r"```runbook-steps\n(.*?)```", re.S)
PROSE_COMMAND = re.compile(r"`([a-z][a-z-]+(?: [a-z][a-z-]+)*)(?: [^`]*)?`")
PROSE_ROUTE = re.compile(r"`(GET|POST|PUT|PATCH|DELETE) (/api/[^`\s]+)`")

FAILURES: list[str] = []
CHECKS = [0]


def check(tag: str, description: str, condition: object) -> None:
    CHECKS[0] += 1
    if condition is not True:
        FAILURES.append(f"FAIL [{CID}-{tag}] {description}")


# ---------------------------------------------------------------------------------------------
# Real facts read from the code
# ---------------------------------------------------------------------------------------------


def resolve(ref: str) -> Any:
    """`path/to/module.py::Name` -> the real top-level object (KeyError when it does not exist)."""
    path, _, name = ref.partition("::")
    if not path.endswith(".py") or not name or not (ROOT / path).is_file():
        raise KeyError(ref)
    rel = path[: -len(".py")]
    if rel.startswith("apps/api/"):
        rel = rel[len("apps/api/") :]
    module = importlib.import_module(rel.replace("/", "."))
    if not hasattr(module, name):
        raise KeyError(ref)
    return getattr(module, name)


def top_commands() -> set[str]:
    parser = worker._parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return set(sub.choices)


def parses(argv: list[str]) -> bool:
    try:
        with redirect_stderr(io.StringIO()):
            worker._parser().parse_args(argv)
    except SystemExit:
        return False
    return True


_ROUTES: set[tuple[str, str]] | None = None


def mounted_routes() -> set[tuple[str, str]]:
    global _ROUTES
    if _ROUTES is None:
        # The real app factory with FTF-0103A's full settings (its proof's own builder, so no
        # setting is restated here).
        app = _load("t0103a_for_1808", FIXTURE_TESTS[2])._build_real_app()
        routes: set[tuple[str, str]] = set()
        for route in app.routes:
            for method in getattr(route, "methods", None) or ():
                routes.add((method, getattr(route, "path", "")))
        # Included routers are wrapped (FastAPI's `_IncludedRouter`); the app's own OpenAPI
        # document lists every mounted operation with its method.
        for path, operations in app.openapi()["paths"].items():
            routes |= {(method.upper(), path) for method in operations}
        _ROUTES = routes
    return _ROUTES


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


_T0703: Any = None
_T0804: Any = None


def t0703() -> Any:
    global _T0703
    if _T0703 is None:
        _T0703 = _load("t0703_for_1808", FIXTURE_TESTS[0])
    return _T0703


def t0804() -> Any:
    global _T0804
    if _T0804 is None:
        _T0804 = _load("t0804_for_1808", FIXTURE_TESTS[1])
    return _T0804


def budget_policy_body() -> dict[str, Any]:
    """A real budget-policy response body: the route's own serializer over a policy row."""
    import types
    from datetime import UTC, datetime

    from app.budget import budget_policy_routes

    now = datetime(2026, 12, 2, tzinfo=UTC)
    row = types.SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        total_amount=Decimal("100"),
        currency="USD",
        scopes_json=["training"],
        reserved_amount=Decimal("40"),
        row_version=1,
        created_by="operator",
        created_at=now,
        updated_at=now,
    )
    body: dict[str, Any] = budget_policy_routes._serialize(cast(Any, row))
    return body


def route_body(step: dict[str, Any]) -> dict[str, Any] | None:
    source = str(step.get("source"))
    if source.endswith("::estimate_training"):
        return estimate_body()
    if source.endswith("::build_budget_policy_router"):
        return budget_policy_body()
    return None


def estimate_body() -> dict[str, Any]:
    """A real paid-start estimate body (FTF-0703 `build_training_estimate` over typed inputs)."""
    return t0703().build()


def dotted(body: Any, path: str) -> bool:
    """True when every list element along `a.b.c` has the field (lists are walked through)."""
    nodes = [body]
    for part in path.split("."):
        nxt: list[Any] = []
        for node in nodes:
            items = node if isinstance(node, list) else [node]
            for item in items:
                if not isinstance(item, dict) or part not in item:
                    return False
                nxt.append(item[part])
        nodes = nxt
    return bool(nodes)


# ---------------------------------------------------------------------------------------------
# The page checks (run on the real page and on every fault-injected copy)
# ---------------------------------------------------------------------------------------------


def prose_of(text: str) -> str:
    return BLOCK.sub("", text)


def check_page(text: str) -> list[str]:
    """Every way the page can be untrue to the code, as a list of findings (empty = true)."""
    found: list[str] = []
    match = BLOCK.search(text)
    if match is None:
        return ["no runbook-steps block"]
    try:
        spec = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        return [f"runbook-steps is not YAML: {exc}"]
    steps = {str(s.get("id")): s for s in spec.get("steps") or [] if isinstance(s, dict)}
    branches = [b for b in spec.get("branches") or [] if isinstance(b, dict)]
    prose = prose_of(text)
    found += _commands(steps, prose)
    found += _routes(steps, prose)
    found += _sources(steps)
    found += _branches(steps, branches, prose)
    found += _numbers(prose)
    found += _negative(prose)
    return found


def _commands(steps: dict[str, Any], prose: str) -> list[str]:
    found: list[str] = []
    argvs: list[list[str]] = []
    for sid, step in steps.items():
        if step.get("kind") != "cli":
            continue
        argv = [str(a) for a in step.get("argv") or []]
        unknown = [a for a in argv if a.startswith("<") and a not in PLACEHOLDERS]
        if unknown:
            found.append(f"{sid}: unknown placeholder {unknown}")
            continue
        real = [PLACEHOLDERS.get(a, a) for a in argv]
        if not argv or not parses(real):
            found.append(f"{sid}: argv does not parse with the real parser: {argv}")
        argvs.append(argv)
    commands = top_commands()
    for quoted in PROSE_COMMAND.finditer(prose):
        words = quoted.group(1).split()
        if words[0] not in commands and not words[0].endswith("-kubernetes"):
            continue
        if not any(argv[: len(words)] == words for argv in argvs):
            found.append(f"prose command `{quoted.group(1)}` is no step's command")
    return found


def _routes(steps: dict[str, Any], prose: str) -> list[str]:
    found: list[str] = []
    mounted = mounted_routes()
    named = set()
    for sid, step in steps.items():
        if step.get("kind") != "route":
            continue
        key = (str(step.get("method")), str(step.get("path")))
        named.add(key)
        if key not in mounted:
            found.append(f"{sid}: {key[0]} {key[1]} is not mounted on the API")
    for quoted in PROSE_ROUTE.finditer(prose):
        if (quoted.group(1), quoted.group(2)) not in named:
            found.append(f"prose route {quoted.group(0)} is no route step")
    return found


def _sources(steps: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for sid, step in steps.items():
        try:
            resolve(str(step.get("source")))
        except (KeyError, ImportError):
            found.append(f"{sid}: source {step.get('source')} does not exist")
        fields: set[str] = set()
        for ref in step.get("results") or []:
            try:
                cls = resolve(str(ref))
            except (KeyError, ImportError):
                found.append(f"{sid}: result {ref} does not exist")
                continue
            if not dataclasses.is_dataclass(cls):
                found.append(f"{sid}: result {ref} is not a result dataclass")
                continue
            fields |= {f.name for f in dataclasses.fields(cls)}
        reads = [str(r) for r in step.get("reads") or []]
        lacking = sorted(REQUIRED_READS.get(sid, set()) - set(reads))
        if lacking:
            found.append(f"{sid}: the operator is not told to read {lacking}")
        if step.get("kind") == "route":
            body = route_body(step)
            if body is None or not reads:
                found.append(f"{sid}: no real response body or no fields to read")
                continue
            missing = [r for r in reads if not dotted(body, r)]
            if missing:
                found.append(f"{sid}: the real response body has no {missing}")
        else:
            missing = [r for r in reads if r not in fields]
            if missing or not fields:
                found.append(f"{sid}: no real result field {missing}")
    return found


def _branches(steps: dict[str, Any], branches: list[dict[str, Any]], prose: str) -> list[str]:
    found: list[str] = []
    ids = {str(b.get("id")) for b in branches}
    missing = sorted(REQUIRED_BRANCHES - ids)
    if missing:
        found.append(f"required branches missing: {missing}")
    table = prose[prose.find("## 4. Decision branches") :]
    for branch in branches:
        bid = branch.get("id")
        if branch.get("step") not in steps:
            found.append(f"{bid}: no step {branch.get('step')}")
        if branch.get("terminal") not in TERMINALS:
            found.append(f"{bid}: terminal {branch.get('terminal')} is not fail-closed")
        codes = [str(c) for c in branch.get("codes") or []]
        try:
            closed = resolve(str(branch.get("code_set")))
        except (KeyError, ImportError):
            found.append(f"{bid}: code set {branch.get('code_set')} does not exist")
            continue
        if isinstance(closed, str):
            closed = (closed,)
        if not isinstance(closed, tuple | frozenset | set) or not codes:
            found.append(f"{bid}: no closed code set or no codes")
            continue
        outside = [c for c in codes if c not in closed]
        if outside:
            found.append(f"{bid}: codes {outside} are not in {branch.get('code_set')}")
        untabled = [c for c in codes if f"`{c}`" not in table]
        if untabled:
            found.append(f"{bid}: codes {untabled} are not in the decision table")
        found += _table_rows(bid, codes, str(branch.get("terminal")), table)
    return found


def _table_rows(bid: object, codes: list[str], terminal: str, table: str) -> list[str]:
    """Every decision-table row naming one of the branch's codes ends in the branch's terminal
    state, and no row's "Ends in" cell claims success."""
    found: list[str] = []
    label = TERMINAL_LABEL.get(terminal, terminal)
    for line in table.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4 or not any(f"`{c}`" in cells[2] for c in codes):
            continue
        if label not in cells[2]:
            found.append(f"{bid}: the table row ends in {cells[2]!r}, not {label}")
        if SUCCESS_WORDS.search(cells[2]):
            found.append(f"{bid}: the table row claims success: {cells[2]!r}")
    return found


def _numbers(prose: str) -> list[str]:
    text = CODE_IDENTIFIER.sub(" ", PROSE_ROUTE.sub(" ", NUMBER_REFERENCES.sub(" ", prose)))
    found = [f"typed-in figure near {m.group(0)!r}" for m in re.finditer(r"\S*\d\S*", text)]
    found += [f"typed-in number word {m.group(0)!r}" for m in NUMBER_WORDS.finditer(text)]
    return found


def sentences(prose: str) -> list[str]:
    normalised = (" ".join(s.split()).lstrip("-| ").rstrip(" |") for s in SENTENCE.split(prose))
    return [s for s in normalised if s]


def _negative(prose: str) -> list[str]:
    found: list[str] = []
    flat = " ".join(prose.split())
    for sentence in (*NEGATIVE_ACCEPTANCE, *FAIL_CLOSED):
        if sentence not in flat:
            found.append(f"pinned sentence missing or changed: {sentence!r}")
    for text in sentences(prose):
        if RISKY.search(text) and text not in REVIEWED_SENTENCES:
            found.append(
                f"an unreviewed sentence about a stand-in, a smaller job or a way around: {text!r}"
            )
    return found


# ---------------------------------------------------------------------------------------------
# P: the real page
# ---------------------------------------------------------------------------------------------


def page_spec(text: str) -> dict[str, Any]:
    match = BLOCK.search(text)
    assert match is not None
    return yaml.safe_load(match.group(1))


def branch_codes(spec: dict[str, Any], bid: str) -> set[str]:
    return {str(c) for b in spec["branches"] if b["id"] == bid for c in b["codes"]}


def section_p(text: str) -> None:
    findings = check_page(text)
    check("P1", f"the page is true to the code on main: {findings}", findings == [])
    spec = page_spec(text)
    clis = [s for s in spec["steps"] if s["kind"] == "cli"]
    routes = [s for s in spec["steps"] if s["kind"] == "route"]
    check(
        "P2",
        "the page covers capacity, leases, estimate, paid start, budget, submit, cost and cleanup",
        {s["id"] for s in spec["steps"]}
        >= {
            "local_capacity",
            "byoc_capacity",
            "lease_state",
            "lease_provision",
            "paid_start_verdict",
            "budget_policy",
            "byoc_submit",
            "actual_cost",
            "local_cleanup",
            "byoc_cleanup",
            "reconcile",
        }
        and len(clis) >= 10
        and len(routes) == 2,
    )
    check(
        "P3",
        "every required branch is present",
        REQUIRED_BRANCHES <= {b["id"] for b in spec["branches"]},
    )


# ---------------------------------------------------------------------------------------------
# D: the branches driven against the real code
# ---------------------------------------------------------------------------------------------


def section_d(text: str) -> None:
    spec = page_spec(text)
    _drive_no_gpu(spec)
    _drive_byoc_no_capacity(spec)
    _drive_paid_start(spec)
    _drive_quota_missing(spec)


def _drive_quota_missing(spec: dict[str, Any]) -> None:
    """The real FTF-0805 admission controls on a namespace without a ResourceQuota."""
    t5 = _load("t0805_for_1808", FIXTURE_TESTS[3])
    cluster = t5.FakeCluster()
    cluster.quotas = []
    findings, _ = t5.psp.validate_cluster_controls(t5.target(), cluster, clock=t5.Clock())
    codes = {f.code for f in findings}
    check(
        "D7",
        f"a namespace without a ResourceQuota: the real admission finds the page's code ({codes})",
        bool(codes & branch_codes(spec, "quota_missing")),
    )


def _drive_no_gpu(spec: dict[str, Any]) -> None:
    """`compute-inventory`, exactly as the page writes it, on a PATH without `nvidia-smi`."""
    step = next(s for s in spec["steps"] if s["id"] == "local_capacity")
    argv = [PLACEHOLDERS.get(str(a), str(a)) for a in step["argv"]]
    bindir = Path(tempfile.mkdtemp(prefix="ftf1808-bin-"))
    root = Path(tempfile.mkdtemp(prefix="ftf1808-root-"))
    work = root / "work"
    work.mkdir()
    try:
        (bindir / "python3").symlink_to(sys.executable)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SOVRA_")}
        env.update(
            {
                "PATH": str(bindir),
                "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(root),
                "SOVRA_TRAINING_WORK_DIR": str(work),
            }
        )
        done = subprocess.run(
            [sys.executable, "-m", "workers.training", *argv],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    finally:
        shutil.rmtree(bindir, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)
    try:
        out = json.loads(done.stdout)
    except ValueError:
        out = {}
    check(
        "D1",
        f"no GPU: `{' '.join(step['argv'])}` -> exit 3, BLOCKED, blocked_external, a no_gpu code "
        f"of the page ({done.returncode} {out.get('status')} {out.get('code')})",
        done.returncode == 3
        and out.get("status") == "BLOCKED"
        and out.get("blocked_external") is True
        and out.get("code") in branch_codes(spec, "no_gpu"),
    )


def _drive_byoc_no_capacity(spec: dict[str, Any]) -> None:
    t4 = t0804()
    k = t4.FakeK8s()
    k.nodes = []
    blocked = t4.provider(k).provision_now(t4.request(gpu_count=1))
    codes = branch_codes(spec, "byoc_no_capacity")
    check(
        "D2",
        "a cluster with no GPU node: provision is BLOCKED gpu_capacity_unavailable, "
        f"blocked_external, no Job created ({getattr(blocked, 'code', blocked)})",
        getattr(blocked, "status", None) == "BLOCKED"
        and getattr(blocked, "code", None) in codes
        and getattr(blocked, "blocked_external", None) is True
        and not t4.creates(k),
    )
    t3 = t0703()
    estimated = t4.provider(k).estimate_now(
        1,
        ce.EstimateRequest(
            device_uuid="",
            config=t3.t806.resolved(),
            rate_profile=t3.t806.rate(),
            budget=t3.t806.budget(),
            as_of=t3.NOW,
            model=t3.t806.model(),
            train_record_count=1200,
            throughput=None,
        ),
    )
    check(
        "D3",
        f"...and the estimate is BLOCKED with the same code ({getattr(estimated, 'code', None)})",
        getattr(estimated, "status", None) == "BLOCKED"
        and getattr(estimated, "code", None) in codes
        and getattr(estimated, "blocked_external", None) is True,
    )


def _drive_paid_start(spec: dict[str, Any]) -> None:
    """The real FTF-0703 verdict: the top-level `paid_start` is the admission, as the page says."""
    t3 = t0703()
    over = branch_codes(spec, "over_budget")
    stop_lag = branch_codes(spec, "stop_lag_unknown")
    for tag, total, reserved in (("D4", "100", "96"), ("D5", "10", "12")):
        body = t3.build(
            t3.est,
            t3.stored(budget=t3.t806.budget(total=Decimal(total), reserved=Decimal(reserved))),
        )
        verdict, device = body["paid_start"], body["devices"][0]["paid_start"]
        check(
            tag,
            f"over budget (total {total}, reserved {reserved}): the real verdict admits nothing "
            f"and the device is refused with the page's codes ({verdict} {device})",
            (verdict["allowed"], verdict["allowed_device_uuids"]) == (False, [])
            and "budget_headroom_exceeded" in device["reasons"]
            and "budget_headroom_exceeded" in over
            and set(device["reasons"]) <= over | stop_lag,
        )
    body = t3.build()
    verdict, device = body["paid_start"], body["devices"][0]["paid_start"]
    check(
        "D6",
        "otherwise admissible inputs: still nothing admitted; the device's only reason is "
        f"stop_lag_headroom_unknown until FTF-H018 ({verdict} {device})",
        (verdict["allowed"], verdict["allowed_device_uuids"]) == (False, [])
        and device == {"allowed": False, "reasons": ["stop_lag_headroom_unknown"]}
        and stop_lag == {"stop_lag_headroom_unknown"},
    )
    verdict = t3.build(expected="a" * 64)["paid_start"]
    check(
        "D8",
        "an expected_inputs_sha256 that no longer matches: the top-level verdict is refused with "
        f"the page's inputs_changed code ({verdict})",
        verdict["allowed"] is False
        and verdict["reasons"] == ["estimate_inputs_changed"]
        and set(verdict["reasons"]) <= branch_codes(spec, "inputs_changed"),
    )
    body = t3.build(t3.est, t3.stored(auto=t3.auto_inputs(hardware=None)))
    check(
        "D9",
        "no hardware profile: the estimate is BLOCKED and the verdict refused with the page's code "
        f"({body['status']} {body['paid_start']})",
        body["status"] == "BLOCKED"
        and body["paid_start"]["allowed"] is False
        and set(body["paid_start"]["reasons"]) == branch_codes(spec, "hardware_unavailable"),
    )


# ---------------------------------------------------------------------------------------------
# F: fault injection on copies of the page (Law 1: each check is shown able to fail)
# ---------------------------------------------------------------------------------------------


def _swap(old: str, new: str, count: int = 1) -> Any:
    def mutate(text: str) -> str:
        if old not in text:
            raise AssertionError(f"fault anchor missing: {old!r}")
        return text.replace(old, new, count)

    return mutate


def _swap_ws(old: str, new: str) -> Any:
    """Like `_swap`, across the page's line wrapping."""
    pattern = re.compile(r"\s+".join(re.escape(w) for w in old.split()))

    def mutate(text: str) -> str:
        if pattern.search(text) is None:
            raise AssertionError(f"fault anchor missing: {old!r}")
        return pattern.sub(new, text, count=1)

    return mutate


def _append(extra: str) -> Any:
    return lambda text: text.replace(
        "## 5. Measured alternatives", extra + "\n\n## 5. Measured alternatives", 1
    )


FAULTS: tuple[tuple[str, Any], ...] = (
    ("a renamed command in a step", _swap("argv: [compute-inventory,", "argv: [compute-inventry,")),
    (
        "a flag the parser does not have",
        _swap('--min-free-storage-gb, "<GIB>"]', '--min-free-gb, "<GIB>"]'),
    ),
    ("a prose command no step runs", _swap("`device-lease status`", "`device-lease inspect`")),
    ("an unknown placeholder", _swap('"<LEASE>"]', '"<LEASE_ID>"]')),
    ("a route that is not mounted", _swap("/training/estimate\n", "/training/estimates\n")),
    ("a route with the wrong method", _swap("method: POST", "method: GET")),
    ("a source symbol that does not exist", _swap("::estimate_training", "::estimate_training_v2")),
    ("a result that does not exist", _swap("::ComputeStatus", "::ComputeState")),
    (
        "a field the result does not have",
        _swap("reads: [state, device_uuid", "reads: [free_gpus, device_uuid"),
    ),
    (
        "a route field the body does not have",
        _swap("devices.paid_start.reasons", "devices.paid_start.why"),
    ),
    (
        "a code outside its closed set",
        _swap("codes: [gpu_capacity_unavailable]", "codes: [gpu_quota_exceeded]"),
    ),
    ("a code set that does not exist", _swap("::RECONCILIATION_CODES", "::RECONCILE_CODES")),
    (
        "a branch that ends in success",
        _swap("terminal: RECONCILIATION_REQUIRED", "terminal: CLEARED"),
    ),
    ("a required branch removed", _swap("  - id: over_budget\n", "  - id: over_budget_old\n")),
    ("a branch code missing from the table", _swap("`invoice_missing`, `invoice_not_final`, ", "")),
    ("a typed-in memory figure", _append("Each device in the pool has 80 GB of memory.")),
    (
        "a typed-in GPU count in a decision step",
        _swap(
            "| Every qualified device busy or too small |",
            "| Fewer than 4 GPUs free on the host |",
        ),
    ),
    ("a typed-in price", _append("A GPU hour costs $2.50 on the default profile.")),
    (
        "a fake-training hint",
        _append("If no GPU is free, run the job on the simulated GPU profile instead."),
    ),
    (
        "an unnoticed scale reduction",
        _append("Reduce the job's GPU count until it fits what is free."),
    ),
    (
        "a scale reduction that only mentions the new config",
        _append(
            "Lower the GPU count in place, outside a new experiment config, to fit what is free."
        ),
    ),
    (
        "the external-blocker sentence removed",
        _swap("Insufficient GPU is an external blocker", "Insufficient GPU is rare"),
    ),
    (
        "the no-unnoticed-reduction sentence removed",
        _swap("is never reduced unnoticed", "may be adjusted"),
    ),
    ("the steps block removed", _swap("```runbook-steps", "```yaml")),
    (
        "the per-device field named as the verdict",
        _swap("reads: [paid_start.allowed,", "reads: [devices.paid_start.allowed,"),
    ),
    (
        "a verdict field the body does not have",
        _swap(
            "paid_start.allowed_device_uuids, paid_start", "paid_start.admitted_devices, paid_start"
        ),
    ),
    (
        "a budget field the body does not have",
        _swap(
            "reads: [total_amount, reserved_amount, available_amount",
            "reads: [total_amount, reserved_amount, remaining_amount",
        ),
    ),
    (
        "the admission sentence flipped",
        _swap(
            "is admitted only when `paid_start.allowed` is true",
            "is admitted when `paid_start.allowed` is false",
        ),
    ),
    (
        "the stop-lag hard stop softened",
        _swap(
            "Treat it as a hard stop, not a warning.",
            "Treat it as a warning; an operator may proceed.",
        ),
    ),
    (
        "an override admitted",
        _swap("No operator action admits a paid start", "An operator action admits a paid start"),
    ),
    (
        "the SETTLED condition dropped",
        _swap_ws(
            "It is SETTLED only when no pending reason remains",
            "It is SETTLED even when a pending reason remains",
        ),
    ),
    (
        "closing a cleanup by hand",
        _swap("never close it by hand.", "close it by hand when it is old."),
    ),
    (
        "a table cell that ends in success",
        _swap(
            "| `BLOCKED_EXTERNAL` (`gpu_capacity_unavailable`) |",
            "| ALLOWED (`gpu_capacity_unavailable`) |",
        ),
    ),
    (
        "a table cell that drops its terminal",
        _swap(
            "| REFUSED (`no_device_with_capacity`, `device_busy`) |",
            "| (`no_device_with_capacity`, `device_busy`) |",
        ),
    ),
    ("a CPU stand-in", _append("If the GPU is busy, train on the CPU instead.")),
    ("a stand-in model", _append("Mark the run complete with a stand-in model.")),
    (
        "a negator in an earlier clause",
        _append("This is not common, but you can run the job on the simulated GPU profile."),
    ),
    ("halving the epochs", _append("Halve the epoch count so the job fits.")),
    (
        "dropping the sequence length",
        _append("Drop the sequence length and resubmit the same job."),
    ),
    ("decreasing the GPU count", _append("Decrease the GPU count of the job.")),
    ("a number word", _append("The pool has eight A100 cards.")),
    ("a bare memory figure", _append("Each card has 40G of memory.")),
    ("a bare budget amount", _append("The budget is 5000 per month.")),
    ("a rate", _append("Expect 1200 tokens per second.")),
)


def section_f(text: str) -> None:
    check("F0", "the clean page has no finding", check_page(text) == [])
    for index, (name, mutate) in enumerate(FAULTS, start=1):
        try:
            findings = check_page(mutate(text))
        except AssertionError as exc:
            findings = []
            name = f"{name} ({exc})"
        check(f"F{index}", f"fault turns the proof red: {name}", bool(findings))


# ---------------------------------------------------------------------------------------------


def main() -> None:
    text = DOC.read_text(encoding="utf-8")
    section_p(text)
    section_d(text)
    section_f(text)
    if FAILURES:
        for failure in FAILURES:
            print(failure, file=sys.stderr)
        print(f"{len(FAILURES)} failure(s) of {CHECKS[0]} checks", file=sys.stderr)
        sys.exit(1)
    print(f"OK {CID}: {CHECKS[0]} checks")


if __name__ == "__main__":
    main()
