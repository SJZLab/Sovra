#!/usr/bin/env python3
"""GOV-F16: the gate job runs as seven legs (a matrix under the one job id `gate`): `core` runs the
steps that do not go through ci_gate_step (lint, unit tests, the harness check, the spec and
exposure gates), and `p1`..`p6` share the per-task proof steps between them. Every proof runs in
exactly one leg; ci-verdict's `needs: gate` aggregates all seven (a failed leg fails `gate`).

Three uses:

  python3 ci_gate_shard.py <command running one tests/...py file>
      The gate job installs this file as "$RUNNER_TEMP/ci_gate_step.py", so every proof step in
      ci.yml calls it unchanged. If the step belongs to another leg it says so and exits 0;
      otherwise it hands the step to the base branch's ci_gate_step.py (installed next to it as
      ci_gate_decide.py), which decides as before whether the change touches the proof's inputs.
      In the `core` leg a proof step exits 0 (it runs in its proof leg). SOVRA_GATE_SHARD unset
      or any other value (a run outside the matrix, a typo) runs the step: any doubt runs, never
      skips.

  python3 ci_gate_shard.py --coverage [--workflow W] [--shards S]
      Fails unless every proof step in the gate job maps to exactly one proof leg, the assignment
      file names only proof legs, and every test it names is still a gate step (a stale entry is
      RED). The `core` leg runs it.

  python3 ci_gate_shard.py --rebalance JOBS_JSON... [--workflow W] [--shards S]
      Rewrites the assignment file from GitHub jobs-API pages of full-scope runs: the median time
      of each proof step, packed longest first onto the least-loaded leg. A step with no timing
      weighs DEFAULT_SECONDS.

A step's key is its one tests/...py argument (the same key ci_gate_step decides on), or, for a
step without exactly one, the whole command. A key missing from the assignment file goes to
p(1 + sha256(key) mod 6): deterministic, so a new proof always lands in the same leg until the
next rebalance.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import statistics
import sys
from datetime import datetime
from pathlib import Path

PROOF_LEGS = ("p1", "p2", "p3", "p4", "p5", "p6")
SHARDS_FILE = "ci/gate-shards.json"
WORKFLOW = ".github/workflows/ci.yml"
DEFAULT_SECONDS = 30.0
GATE_CALL = re.compile(r'python3 "\$RUNNER_TEMP/ci_gate_step\.py" (.+)$')
JOB_HEADER = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")


def step_key(cmd: list[str]) -> str:
    tests = [a for a in cmd if a.startswith("tests/") and a.endswith(".py")]
    return tests[0] if len(tests) == 1 else " ".join(cmd)


def default_leg(key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return PROOF_LEGS[int.from_bytes(digest[:8], "big") % len(PROOF_LEGS)]


def load_assignment(path: str | Path = SHARDS_FILE) -> dict[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    assignment = data.get("assignment", {})
    if not isinstance(assignment, dict):
        raise ValueError("assignment is not a mapping")
    return {str(k): str(v) for k, v in assignment.items()}


def leg_of(key: str, assignment: dict[str, str]) -> str:
    leg = assignment.get(key)
    return leg if leg in PROOF_LEGS else default_leg(key)


def gate_block(workflow_text: str) -> list[str]:
    lines = workflow_text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.rstrip() == "  gate:"), None)
    if start is None:
        raise ValueError("the workflow has no `gate` job")
    end = next((i for i in range(start + 1, len(lines)) if JOB_HEADER.match(lines[i])), len(lines))
    return lines[start:end]


def gate_steps(workflow_text: str) -> list[tuple[str, str]]:
    """(step name, key) for every proof step of the gate job, in order."""
    steps: list[tuple[str, str]] = []
    name = ""
    for line in gate_block(workflow_text):
        stripped = line.strip()
        if stripped.startswith("- name:"):
            name = stripped[len("- name:") :].strip(' "')
        elif stripped.startswith("- "):
            name = stripped[2:]
        m = GATE_CALL.search(stripped)
        if m:
            steps.append((name, step_key(shlex.split(m.group(1)))))
    return steps


def coverage_findings(workflow_text: str, assignment: dict[str, str]) -> list[str]:
    found: list[str] = []
    keys = [key for _, key in gate_steps(workflow_text)]
    if not keys:
        found.append("the gate job has no proof steps (ci_gate_step calls) to share out")
    for key, leg in sorted(assignment.items()):
        if leg not in PROOF_LEGS:
            found.append(f"{key} is assigned to {leg!r}, which is not a proof leg {PROOF_LEGS}")
    for key in sorted(set(assignment) - set(keys)):
        found.append(f"{key} is in {SHARDS_FILE} but is no longer a gate step (stale entry)")
    # Every key then runs in exactly one leg: leg_of maps it to its listed proof leg or, when it is
    # unlisted or listed with a non-proof leg (a finding above), to its sha256 default.
    return found


def rebalance(
    workflow_text: str, job_pages: list[dict], legs: tuple[str, ...] = PROOF_LEGS
) -> tuple[dict[str, str], dict[str, float]]:
    """(assignment, seconds per leg) from jobs-API pages of full-scope runs."""
    # A sharded run lists every proof step in every leg (about 1 s in the legs that skip it), so a
    # step's time in one run is its longest time in any of that run's gate legs; across runs,
    # the median of those.
    per_run: dict[tuple[object, str], float] = {}
    for page in job_pages:
        for job in page.get("jobs", []):
            if not str(job.get("name", "")).startswith("gate"):
                continue
            for step in job.get("steps", []):
                if step.get("started_at") and step.get("completed_at"):
                    took = (_time(step["completed_at"]) - _time(step["started_at"])).total_seconds()
                    run_step = (job.get("run_id"), step["name"])
                    per_run[run_step] = max(per_run.get(run_step, 0.0), took)
    by_name: dict[str, list[float]] = {}
    for (_run, name), took in per_run.items():
        by_name.setdefault(name, []).append(took)
    weight: dict[str, float] = {}
    for name, key in gate_steps(workflow_text):
        seconds = statistics.median(by_name[name]) if name in by_name else DEFAULT_SECONDS
        weight[key] = weight.get(key, 0.0) + max(seconds, 1.0)
    load = {leg: 0.0 for leg in legs}
    assignment: dict[str, str] = {}
    for key in sorted(weight, key=lambda k: (-weight[k], k)):
        leg = min(legs, key=lambda name: (load[name], name))
        assignment[key] = leg
        load[leg] += weight[key]
    return dict(sorted(assignment.items())), load


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _modes(args: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="ci_gate_shard.py")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--coverage", action="store_true")
    mode.add_argument("--rebalance", nargs="+", metavar="JOBS_JSON")
    ap.add_argument("--workflow", default=WORKFLOW)
    ap.add_argument("--shards", default=SHARDS_FILE)
    return ap.parse_args(args)


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args[:1] == ["--coverage"] or args[:1] == ["--rebalance"]:
        opts = _modes(args)
        workflow = Path(opts.workflow).read_text(encoding="utf-8")
    if args[:1] == ["--coverage"]:
        try:
            assignment = load_assignment(opts.shards)
        except (OSError, ValueError) as exc:
            print(f"gate-shards: cannot read the assignment: {exc}", file=sys.stderr)
            return 1
        found = coverage_findings(workflow, assignment)
        for line in found:
            print(f"::error::gate-shards: {line}")
        steps = gate_steps(workflow)
        counts = {leg: 0 for leg in PROOF_LEGS}
        for _, key in steps:
            counts[leg_of(key, assignment)] += 1
        print(f"gate-shards: {len(steps)} proof steps over {counts}; {len(found)} finding(s)")
        return 1 if found else 0
    if args[:1] == ["--rebalance"]:
        pages = [json.loads(Path(p).read_text(encoding="utf-8")) for p in opts.rebalance]
        assignment, load = rebalance(workflow, pages)
        out = Path(opts.shards)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(
                {
                    "about": "GOV-F16: which gate leg runs each proof step; written by "
                    "scripts/ci_gate_shard.py --rebalance from full-scope run timings. A step "
                    "not listed runs in p(1 + sha256(key) mod 6).",
                    "legs": list(PROOF_LEGS),
                    "assignment": assignment,
                },
                indent=1,
                sort_keys=False,
            )
            + "\n",
            encoding="utf-8",
        )
        print(
            "gate-shards: estimated minutes per leg", {k: round(v / 60, 1) for k, v in load.items()}
        )
        return 0
    cmd = args
    if not cmd:
        print("usage: ci_gate_step.py <command running one tests/...py file>", file=sys.stderr)
        return 2
    shard = os.environ.get("SOVRA_GATE_SHARD", "")
    key = step_key(cmd)
    if shard == "core":  # the core leg runs no proof step: each runs in its one proof leg
        print(f"gate-shard: {key} runs in a proof leg, not core")
        return 0
    if shard in PROOF_LEGS:
        try:
            leg = leg_of(key, load_assignment(os.environ.get("SOVRA_GATE_SHARDS", SHARDS_FILE)))
        except (OSError, ValueError) as exc:  # any doubt runs the step
            leg, why = shard, f"the assignment could not be read ({exc})"
            print(f"gate-shard: running in {shard}: {why}", flush=True)
        if PROOF_LEGS.index(leg) != PROOF_LEGS.index(shard):  # both proof legs by now
            print(f"gate-shard: {key} runs in leg {leg}, not {shard}")
            return 0
    else:
        print(
            f"gate-shard: SOVRA_GATE_SHARD={shard!r} is not a proof leg; running the step",
            flush=True,  # before execv replaces this process
        )
    decide = Path(__file__).with_name("ci_gate_decide.py")
    if not decide.is_file():  # no decide script installed: run the step itself
        import subprocess

        return subprocess.call(cmd)
    os.execv(sys.executable, [sys.executable, str(decide), *cmd])
    return 0  # not reached


if __name__ == "__main__":
    sys.exit(main(sys.argv))
