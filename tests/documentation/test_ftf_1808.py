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
     step's dotted fields are read from a real estimate body (FTF-0703's `build_training_estimate`).
  4. Branches: every required branch is present, ends in a fail-closed terminal state, and its
     codes all belong to the real closed code set it names; each code is also in the prose table.
  5. No typed-in numbers: the prose quotes no capacity, memory, price or duration figure -- every
     number is read live from a step.
  6. Negative acceptance: the page states that insufficient GPU is an external blocker and that the
     declared scale is never reduced unnoticed; any sentence about fake/simulated training is a
     negation, and any sentence about shrinking a job either routes it through a new experiment
     config and a new estimate or is a negation.

Driven against the real code (section D; the codes observed must be the page's own):
  - no GPU: `python -m workers.training compute-inventory` on a host whose PATH has no
    `nvidia-smi` -> exit 3, BLOCKED with `blocked_external` and a `no_gpu` code;
  - a BYOC cluster without GPU capacity: the real provider's `provision` and `estimate` on a
    cluster with no GPU node -> `gpu_capacity_unavailable`, `blocked_external`, no Job created;
  - over budget: the real paid-start verdict on a budget whose headroom is below the worst case,
    and on a negative remaining budget -> not allowed, `budget_headroom_exceeded`;
  - stop-lag headroom: the real verdict on otherwise admissible inputs -> not allowed, only
    `stop_lag_headroom_unknown` (FTF-H018 is not built).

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
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from typing import Any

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
    "cost_pending",
    "cleanup_unverified",
}
NEGATIVE_ACCEPTANCE = (
    "Insufficient GPU is an external blocker",
    "The declared scale of a job is never reduced unnoticed",
)
# A capacity, memory, money or time figure typed into the prose (section numbers such as 70.3 and
# task ids are not quantities).
TYPED_NUMBER = re.compile(
    r"(?:[$€£]\s?\d)|\b\d[\d,.]*\s?(?:GB|GiB|MB|MiB|TB|TiB|GPUs?|USD|EUR|SAR|hours?|hrs?|h|"
    r"minutes?|mins?|seconds?|secs?|%|x)\b",
    re.I,
)
FAKE_WORDS = re.compile(r"fake|simulat|placeholder|dummy|mock|cpu run|cpu fallback", re.I)
SHRINK_WORDS = re.compile(
    r"\b(reduc\w*|lower\w*|shrink\w*|smaller|fewer|cut\w*|downsiz\w*)\b", re.I
)
# A sentence negates a fake or shrink path only when the negator comes BEFORE the word it negates
# ("is never permission to substitute fake training"); "no" is not one ("if no GPU is free, run
# it on the simulated profile" offers the fake path).
NEGATOR = re.compile(r"\b(never|not|none|nor|refuses|refused)\b", re.I)
REROUTE = re.compile(r"\b(is|as|through) a new experiment config\b", re.I)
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
    body: dict[str, Any] | None = None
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
        if step.get("kind") == "route":
            if reads:
                body = estimate_body() if body is None else body
                missing = [r for r in reads if not dotted(body, r)]
                if missing:
                    found.append(f"{sid}: the real estimate body has no {missing}")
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
        if not isinstance(closed, tuple | frozenset | set) or not codes:
            found.append(f"{bid}: no closed code set or no codes")
            continue
        outside = [c for c in codes if c not in closed]
        if outside:
            found.append(f"{bid}: codes {outside} are not in {branch.get('code_set')}")
        untabled = [c for c in codes if f"`{c}`" not in table]
        if untabled:
            found.append(f"{bid}: codes {untabled} are not in the decision table")
        if f"`{branch.get('terminal')}`" not in table and branch.get("terminal") in (
            "BLOCKED_EXTERNAL",
        ):
            found.append(f"{bid}: the table does not show {branch.get('terminal')}")
    return found


def _numbers(prose: str) -> list[str]:
    return [f"typed-in figure {m.group(0)!r}" for m in TYPED_NUMBER.finditer(prose)]


def _unnegated(words: re.Pattern[str], text: str) -> bool:
    """True when `words` occurs in the sentence with no negator before its first occurrence."""
    hit = words.search(text)
    return hit is not None and NEGATOR.search(text[: hit.start()]) is None


def _negative(prose: str) -> list[str]:
    found: list[str] = []
    flat = " ".join(prose.split())
    for sentence in NEGATIVE_ACCEPTANCE:
        if sentence not in flat:
            found.append(f"negative acceptance missing: {sentence!r}")
    for sentence in SENTENCE.split(prose):
        text = " ".join(sentence.split())
        if _unnegated(FAKE_WORDS, text):
            found.append(f"a fake/simulated path offered: {text[:120]!r}")
        if _unnegated(SHRINK_WORDS, text) and not REROUTE.search(text):
            found.append(f"a scale reduction without a new experiment config: {text[:120]!r}")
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
    t3 = t0703()
    over = branch_codes(spec, "over_budget")
    stop_lag = branch_codes(spec, "stop_lag_unknown")
    for tag, total, reserved in (("D4", "100", "96"), ("D5", "10", "12")):
        body = t3.build(
            t3.est,
            t3.stored(budget=t3.t806.budget(total=Decimal(total), reserved=Decimal(reserved))),
        )
        verdict = body["devices"][0]["paid_start"]
        check(
            tag,
            f"over budget (total {total}, reserved {reserved}): the real verdict refuses with the "
            f"page's codes ({verdict})",
            verdict["allowed"] is False
            and "budget_headroom_exceeded" in verdict["reasons"]
            and "budget_headroom_exceeded" in over
            and set(verdict["reasons"]) <= over | stop_lag,
        )
    verdict = t3.build()["devices"][0]["paid_start"]
    check(
        "D6",
        f"otherwise admissible inputs: still refused, only stop_lag_headroom_unknown ({verdict})",
        verdict == {"allowed": False, "reasons": ["stop_lag_headroom_unknown"]}
        and stop_lag == {"stop_lag_headroom_unknown"},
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
