#!/usr/bin/env python3
"""GOV-F16 -- the gate job's legs (scripts.ci_gate_shard), proven without pytest so the mutation
gate can judge the new script with it.

G1 a step's key is its one tests/...py argument, otherwise the whole command;
G2 the default leg is p(1 + sha256(key)[:8] mod 6), pinned on fixed keys;
G3 the leg map: a listed proof leg wins, anything else falls back to the default; an unreadable
   or malformed map is an error;
G4 the gate job's proof steps are read from ci.yml (and a workflow with no gate job is an error);
G5 coverage: the real ci.yml and map are clean; a stale entry, a non-proof leg and a gate with no
   proof steps are each a finding, and --coverage exits 1 on them, 0 when clean;
G6 rebalance packs longest first and --rebalance writes a map that covers every step;
G7 the filter: a proof of another leg and every proof in core exit 0 without running; its own
   leg's proofs, and every proof when SOVRA_GATE_SHARD is unset or unknown or the map unreadable,
   are handed to ci_gate_decide.py (or run directly when it is absent); no command is usage 2;
G8 a change to scripts/ci_gate_shard.py runs every gate proof and every integration job.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import ci_gate_shard as gsh  # noqa: E402
from scripts import ci_gate_step, ci_policy  # noqa: E402

RESULTS: list[bool] = []
CI = ROOT / ".github/workflows/ci.yml"
RUN = 'run: python3 "$RUNNER_TEMP/ci_gate_step.py"'
PINNED = ["p1", "p4", "p3", "p2", "p2", "p6", "p5", "p5"]


def check(cid: str, what: str, ok: bool) -> None:
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} [{cid}] {what}")


def raises(fn: Callable[..., object], *args: object) -> bool:
    try:
        fn(*args)
    except (ValueError, OSError, json.JSONDecodeError):
        return True
    return False


def run_filter(
    tmp: Path, shard: str | None, shards: str, decide: bool = True
) -> subprocess.CompletedProcess[str]:
    (tmp / "ci_gate_step.py").write_text((ROOT / "scripts/ci_gate_shard.py").read_text())
    decide_file = tmp / "ci_gate_decide.py"
    if decide:
        decide_file.write_text("import sys\nprint('DECIDED', sys.argv[1:])\n")
    elif decide_file.exists():
        decide_file.unlink()
    env = {"PATH": "/usr/bin:/bin", "SOVRA_GATE_SHARDS": shards}
    if shard is not None:
        env["SOVRA_GATE_SHARD"] = shard
    return subprocess.run(
        [sys.executable, str(tmp / "ci_gate_step.py"), "echo", "RAN", "tests/tasks/test_x.py"],
        capture_output=True,
        text=True,
        env=env,
    )


def main() -> int:
    # G1
    check(
        "G1",
        "one test argument is the key",
        gsh.step_key(["uv", "run", "python3", "tests/tasks/test_a.py", "--x"])
        == "tests/tasks/test_a.py",
    )
    check(
        "G1",
        "no test argument: the whole command",
        gsh.step_key(["python3", "scripts/x.py"]) == "python3 scripts/x.py",
    )
    check(
        "G1",
        "two test arguments: the whole command",
        gsh.step_key(["tests/a.py", "tests/b.py"]) == "tests/a.py tests/b.py",
    )
    check(
        "G1",
        "a tests/ path that is not .py is no key",
        gsh.step_key(["tests/a.ts"]) == "tests/a.ts",
    )

    # G2
    got = [gsh.default_leg(f"tests/tasks/t{i}.py") for i in range(8)]
    check("G2", f"the default leg is pinned on fixed keys ({got})", got == PINNED)
    formula = all(
        gsh.default_leg(k)
        == gsh.PROOF_LEGS[int.from_bytes(hashlib.sha256(k.encode()).digest()[:8], "big") % 6]
        for k in (f"tests/tasks/k{i}.py" for i in range(64))
    )
    check("G2", "the default leg follows the formula over 64 keys", formula)
    check("G2", "six proof legs", gsh.PROOF_LEGS == ("p1", "p2", "p3", "p4", "p5", "p6"))

    # G3
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        good = tmp / "good.json"
        good.write_text(json.dumps({"assignment": {"tests/a.py": "p3", "tests/b.py": "core"}}))
        loaded = gsh.load_assignment(good)
        check(
            "G3", "a map loads as {key: leg}", loaded == {"tests/a.py": "p3", "tests/b.py": "core"}
        )
        check("G3", "a listed proof leg wins", gsh.leg_of("tests/a.py", loaded) == "p3")
        check(
            "G3",
            "a listed non-proof leg falls back to the default",
            gsh.leg_of("tests/b.py", loaded) == gsh.default_leg("tests/b.py"),
        )
        check(
            "G3",
            "an unlisted key gets the default",
            gsh.leg_of("tests/c.py", loaded) == gsh.default_leg("tests/c.py"),
        )
        bad = tmp / "bad.json"
        bad.write_text(json.dumps({"assignment": ["tests/a.py"]}))
        check(
            "G3",
            "an assignment that is not a mapping is an error",
            raises(gsh.load_assignment, bad),
        )
        check("G3", "a missing map is an error", raises(gsh.load_assignment, tmp / "missing.json"))
        empty = tmp / "empty.json"
        empty.write_text("{}")
        check("G3", "a map with no assignment is empty", gsh.load_assignment(empty) == {})

    # G4
    workflow = CI.read_text()
    steps = gsh.gate_steps(workflow)
    keys = [k for _, k in steps]
    check(
        "G4",
        f"the gate job's proof steps are read ({len(steps)})",
        len(steps) > 300 and len(set(keys)) == len(keys),
    )
    named = dict(steps)
    check(
        "G4",
        "a step's name and key are read together",
        any(
            n.startswith("FTF-R008-P3b negative-test proof")
            and k == "tests/tasks/test_ftf_r008_p3b.py"
            for n, k in named.items()
        ),
    )
    check(
        "G4",
        "a workflow with no gate job is an error",
        raises(gsh.gate_block, "jobs:\n  other:\n    steps: []\n"),
    )
    tiny = (
        "jobs:\n  gate:\n    steps:\n      - uses: actions/checkout@x\n"
        '      - name: "Quoted"\n        ' + RUN + " uv run python3 tests/tasks/test_q.py\n"
        "      - name: plain   \n        " + RUN + " python3 scripts/y.py --flag\n"
        "      - " + RUN + " python3 tests/tasks/test_r.py   \n"
        "  after:\n    steps:\n"
        "      - name: not gate\n        " + RUN + " python3 tests/tasks/test_z.py\n"
    )
    check(
        "G4",
        "names are unquoted, keys parsed, and only the gate job is read",
        gsh.gate_steps(tiny)
        == [
            ("Quoted", "tests/tasks/test_q.py"),
            ("plain", "python3 scripts/y.py --flag"),
            (RUN + " python3 tests/tasks/test_r.py", "tests/tasks/test_r.py"),
        ],
    )

    # G5
    assignment = gsh.load_assignment(ROOT / gsh.SHARDS_FILE)
    check(
        "G5",
        "the real workflow and map are clean",
        gsh.coverage_findings(workflow, assignment) == [],
    )
    stale = gsh.coverage_findings(workflow, {**assignment, "tests/tasks/test_gone.py": "p1"})
    check(
        "G5",
        f"a stale entry is a finding ({stale})",
        len(stale) == 1 and "stale entry" in stale[0] and "test_gone" in stale[0],
    )
    key = keys[0]
    bad_leg = gsh.coverage_findings(workflow, {**assignment, key: "core"})
    check(
        "G5",
        f"a non-proof leg is a finding ({bad_leg})",
        len(bad_leg) == 1 and "not a proof leg" in bad_leg[0],
    )
    upper = gsh.coverage_findings(workflow, {**assignment, key: "P1"})
    check(
        "G5",
        f"a leg in another case is a finding ({upper})",
        len(upper) == 1 and "'P1'" in upper[0],
    )
    none = gsh.coverage_findings("jobs:\n  gate:\n    steps:\n      - run: true\n", {})
    check(
        "G5",
        f"no proof steps is a finding ({none})",
        len(none) == 1 and "no proof steps" in none[0],
    )
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        shards = tmp / "s.json"
        shards.write_text(
            json.dumps({"assignment": {**assignment, "tests/tasks/test_gone.py": "p2"}})
        )
        red = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci_gate_shard.py"),
                "--coverage",
                "--workflow",
                str(CI),
                "--shards",
                str(shards),
            ],
            capture_output=True,
            text=True,
        )
        check(
            "G5",
            "--coverage exits 1 on a stale entry and names it",
            red.returncode == 1
            and "::error::gate-shards:" in red.stdout
            and "test_gone" in red.stdout,
        )
        green = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci_gate_shard.py"),
                "--coverage",
                "--workflow",
                str(CI),
                "--shards",
                str(ROOT / gsh.SHARDS_FILE),
            ],
            capture_output=True,
            text=True,
        )
        check(
            "G5",
            f"--coverage exits 0 on the real map ({green.stdout.strip()[-80:]})",
            green.returncode == 0
            and "0 finding(s)" in green.stdout
            and f"{len(steps)} proof steps" in green.stdout,
        )
        unreadable = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci_gate_shard.py"),
                "--coverage",
                "--shards",
                str(tmp / "missing.json"),
            ],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )
        check(
            "G5",
            "--coverage exits 1 when the map cannot be read",
            unreadable.returncode == 1 and "cannot read" in unreadable.stderr,
        )

    # G6
    wf = "jobs:\n  gate:\n    steps:\n" + "".join(
        f"      - name: Step{i}\n        {RUN} uv run python3 tests/tasks/test_{i}.py\n"
        for i in range(9)
    )
    seconds = [400, 300, 200, 100, 100, 100, 50, 50, 0]
    pages: list[dict[str, Any]] = [
        {
            "jobs": [
                {
                    "name": "build",
                    "steps": [
                        {
                            "name": "Step0",
                            "started_at": "2026-01-01T00:00:00Z",
                            "completed_at": "2026-01-01T09:00:00Z",
                        }
                    ],
                }
            ]
        },
        {
            "jobs": [
                {
                    "name": "gate (p2)",
                    "run_id": 7,
                    "steps": [
                        {
                            "name": f"Step{i}",
                            "started_at": "2026-01-01T00:00:00Z",
                            "completed_at": f"2026-01-01T00:{s // 60:02d}:{s % 60:02d}Z",
                        }
                        for i, s in enumerate(seconds[:8])
                    ]
                    + [
                        {
                            "name": "Step8",
                            "started_at": "2026-01-01T00:00:00Z",
                            "completed_at": None,
                        }
                    ],
                }
            ]
        },
    ]
    # The same run's other legs list every step at about 1 s (they skip it): the longest wins.
    pages.append(
        {
            "jobs": [
                {
                    "name": f"gate (p{leg})",
                    "run_id": 7,
                    "steps": [
                        {
                            "name": f"Step{i}",
                            "started_at": "2026-01-01T00:00:00Z",
                            "completed_at": "2026-01-01T00:00:01Z",
                        }
                        for i in range(8)
                    ],
                }
                for leg in (1, 3, 4)
            ]
        }
    )
    packed, load = gsh.rebalance(wf, pages)
    # A second run where Step0 took 600 s and Step1 took 100 s: per step, the median over runs.
    second = {
        "jobs": [
            {
                "name": "gate (p5)",
                "run_id": 8,
                "steps": [
                    {
                        "name": "Step0",
                        "started_at": "2026-01-01T00:00:00Z",
                        "completed_at": "2026-01-01T00:10:00Z",
                    },
                    {
                        "name": "Step1",
                        "started_at": "2026-01-01T00:00:00Z",
                        "completed_at": "2026-01-01T00:01:40Z",
                    },
                ],
            }
        ]
    }
    _, load2 = gsh.rebalance(wf, [*pages, second])
    check(
        "G6",
        f"per step: the longest leg in a run, the median over runs ({sorted(load2.values())})",
        max(load2.values()) == 500.0  # Step0: median(400, 600)
        and abs(sum(load2.values()) - sum(load.values())) < 1e-6,  # Step1: median(300, 100) = 200
        and abs(sum(load2.values()) - sum(load.values()) - 100.0 + 100.0) < 1e-6,
    )
    check(
        "G6",
        f"longest first onto the least-loaded leg ({load})",
        sorted(load.values()) == [130.0, 150.0, 150.0, 200.0, 300.0, 400.0],
    )
    check(
        "G6",
        "the longest step has a leg to itself",
        sum(1 for k, v in packed.items() if v == packed["tests/tasks/test_0.py"]) == 1,
    )
    check(
        "G6",
        "a step with no timing weighs the default 30 s",
        abs(sum(load.values()) - (sum(seconds[:8]) + gsh.DEFAULT_SECONDS)) < 1e-6,
    )
    check(
        "G6",
        "the packed map covers every step",
        gsh.coverage_findings(wf, packed) == [] and len(packed) == 9,
    )
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        (tmp / "wf.yml").write_text(wf)
        (tmp / "p.json").write_text(json.dumps(pages[1]))
        out = tmp / "ci" / "map.json"
        written = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci_gate_shard.py"),
                "--rebalance",
                str(tmp / "p.json"),
                "--workflow",
                str(tmp / "wf.yml"),
                "--shards",
                str(out),
            ],
            capture_output=True,
            text=True,
            cwd=tmp,  # a mutant that loses --shards writes into tmp, never the repository's map
        )
        data = json.loads(out.read_text()) if out.is_file() else {}
        check(
            "G6",
            "--rebalance writes the legs and a covering map",
            written.returncode == 0
            and data.get("legs") == list(gsh.PROOF_LEGS)
            and gsh.coverage_findings(wf, data.get("assignment", {})) == [],
        )

    # G7
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        shards = tmp / "s.json"
        shards.write_text(json.dumps({"assignment": {"tests/tasks/test_x.py": "p1"}}))
        own = run_filter(tmp, "p1", str(shards))
        check(
            "G7",
            "its own leg's proof goes to the decide script with its argv",
            own.returncode == 0
            and "DECIDED ['echo', 'RAN', 'tests/tasks/test_x.py']" in own.stdout,
        )
        other = run_filter(tmp, "p2", str(shards))
        check(
            "G7",
            "another leg's proof exits 0 unrun and names its leg",
            other.returncode == 0
            and "DECIDED" not in other.stdout
            and "runs in leg p1, not p2" in other.stdout,
        )
        core = run_filter(tmp, "core", str(shards))
        check(
            "G7",
            "core runs no proof",
            core.returncode == 0 and "DECIDED" not in core.stdout and "not core" in core.stdout,
        )
        for shard in (None, "", "p7", "P1", "P2", "CORE", " p2"):
            ran = run_filter(tmp, shard, str(shards))
            check(
                "G7",
                f"SOVRA_GATE_SHARD={shard!r} runs the step",
                ran.returncode == 0 and "DECIDED" in ran.stdout and "not a proof leg" in ran.stdout,
            )
        unreadable = run_filter(tmp, "p3", str(tmp / "missing.json"))
        check(
            "G7",
            "an unreadable map runs the step",
            unreadable.returncode == 0
            and "DECIDED" in unreadable.stdout
            and "could not be read" in unreadable.stdout,
        )
        direct = run_filter(tmp, "p1", str(shards), decide=False)
        check(
            "G7",
            "no decide script: the step itself runs",
            direct.returncode == 0 and "RAN tests/tasks/test_x.py" in direct.stdout,
        )
        usage = subprocess.run(
            [sys.executable, str(tmp / "ci_gate_step.py")], capture_output=True, text=True
        )
        check("G7", "no command is usage 2", usage.returncode == 2 and "usage" in usage.stderr)

    # G8
    check(
        "G8",
        "a change to the shard script runs every gate proof",
        "scripts/ci_gate_shard.py" in ci_gate_step.FULL_RUN_FILES,
    )
    check("G8", "and every integration job", "scripts/ci_gate_shard.py" in ci_policy.FULL_RUN_FILES)

    failed = RESULTS.count(False)
    print(f"GOV-F16: {len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
